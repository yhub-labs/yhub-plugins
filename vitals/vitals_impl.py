"""vitals implementation: one cached sample of the local machine, plus the text each card shows.

Host-free on purpose (same split as the other plugins): the adapter in ``plugin.py`` turns a
:class:`VitalsError` into a translated message and decides which card shows what.

There is no ``psutil`` in the host and a plugin must not add a dependency to it, so this reads what
macOS already has — but **not** ``top``: that costs about a second per call, and a panel polling
every few seconds would burn a core to measure the machine. Instead:

* ``host_statistics(HOST_CPU_LOAD_INFO)`` via ``ctypes`` — the same cumulative tick counters ``top``
  reads, one syscall, exact user/sys/idle deltas between two samples
* ``sysctl``         memory size, page size, cores, load average, swap, boot time
* ``vm_stat``        active / wired / compressor / free pages
* ``df -k``          disk usage
* ``netstat -ibn``   per-interface byte counters (the rate is a delta between two samples)
* ``pmset -g batt``  charge, state, time remaining; ``ioreg`` adds the cycle count
* ``ps -A -o pcpu=`` top processes and the process count
* ``docker info``    container/image counts, when the CLI answers

Every command runs with ``LC_ALL=C`` so the text being parsed never depends on the user's locale, and
each one is wrapped in a timeout: a hung ``ps`` must not hang the wall.
"""

from __future__ import annotations

import ctypes
import ctypes.util
import json
import os
import pathlib
import platform
import re
import subprocess
import threading
import time
from typing import Any

CONFIG_NAME = "vitals.json"
TIMEOUT = 5.0
DOCKER_TIMEOUT = 2.0
CACHE_TTL = 3.0
_DEFAULT = {"interval": 3, "disk_path": "/", "iface": "", "docker": True, "processes": 5}


class VitalsError(Exception):
    """``code`` is a stable token the adapter translates; ``detail`` is user-visible context."""

    def __init__(self, code: str, detail: str = ""):
        super().__init__(detail or code)
        self.code = code
        self.detail = detail


def supported() -> bool:
    """macOS only for now: every parser below reads a macOS command or a Mach call."""
    return platform.system() == "Darwin"


# ---------------------------------------------------------------- config


def config_dir() -> pathlib.Path:
    explicit = os.environ.get("YHUB_SETTINGS_FILE", "").strip()
    if explicit:
        return pathlib.Path(explicit).expanduser().parent
    raw = os.environ.get("YHUB_CONFIG_DIR", "").strip()
    if raw:
        return pathlib.Path(raw).expanduser()
    return pathlib.Path.home() / ".yhub"


def config_path() -> pathlib.Path:
    return config_dir() / CONFIG_NAME


def _int(value: Any, default: int, low: int, high: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return max(low, min(number, high))


def make_config(raw: dict[str, Any]) -> dict[str, Any]:
    """Validated config; one place so the panel and the file agree."""
    return {
        "interval": _int(raw.get("interval"), _DEFAULT["interval"], 1, 60),
        "disk_path": str(raw.get("disk_path") or _DEFAULT["disk_path"])[:200],
        "iface": str(raw.get("iface") or "")[:32],
        "docker": raw.get("docker") is not False,
        "processes": _int(raw.get("processes"), _DEFAULT["processes"], 1, 12),
    }


def load_config() -> dict[str, Any]:
    raw: dict[str, Any] = {}
    try:
        candidate = json.loads(config_path().read_text(encoding="utf-8"))
        if isinstance(candidate, dict):
            raw = candidate
    except (OSError, ValueError):
        raw = {}
    return make_config(raw)


def save_config(cfg: dict[str, Any]) -> dict[str, Any]:
    clean = make_config(cfg)
    path = config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(clean, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return clean


# ---------------------------------------------------------------- command helpers

_lock = threading.Lock()
_cache: dict[str, Any] = {"ts": 0.0, "data": None}
_net_last: dict[str, Any] = {}
_cpu_last: dict[str, Any] = {}
_battery_seen: bool | None = None


def _run(cmd: list[str], *, timeout: float = TIMEOUT) -> str:
    """Run one command with a stable locale; a missing binary or a timeout is a ``VitalsError``."""
    env = dict(os.environ)
    env["LC_ALL"] = "C"
    try:
        finished = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout,
                                  env=env, check=False)
    except FileNotFoundError as exc:
        raise VitalsError("missing", cmd[0]) from exc
    except subprocess.TimeoutExpired as exc:
        raise VitalsError("timeout", cmd[0]) from exc
    except OSError as exc:
        raise VitalsError("exec", cmd[0]) from exc
    if finished.returncode != 0:
        raise VitalsError("exec", f"{cmd[0]} ({finished.returncode})")
    return finished.stdout


def _maybe(cmd: list[str], *, timeout: float = TIMEOUT) -> str:
    """Like :func:`_run` but an unavailable command is an empty string, not an error."""
    try:
        return _run(cmd, timeout=timeout)
    except VitalsError:
        return ""


# ---------------------------------------------------------------- CPU (Mach, no subprocess)

#: HOST_CPU_LOAD_INFO: `integer_t cpu_ticks[CPU_STATE_MAX]` with USER, SYSTEM, IDLE, NICE.
_HOST_CPU_LOAD_INFO = 3
_libc: ctypes.CDLL | None = None


class _CpuLoad(ctypes.Structure):
    _fields_ = [("ticks", ctypes.c_uint32 * 4)]


def _libc_handle() -> ctypes.CDLL | None:
    global _libc
    if _libc is None:
        try:
            _libc = ctypes.CDLL(ctypes.util.find_library("c") or "/usr/lib/libSystem.B.dylib")
        except OSError:
            return None
    return _libc


def _cpu_ticks() -> list[int] | None:
    libc = _libc_handle()
    if libc is None:
        return None
    try:
        libc.mach_host_self.restype = ctypes.c_uint
        info = _CpuLoad()
        count = ctypes.c_uint(4)
        result = libc.host_statistics(ctypes.c_uint(libc.mach_host_self()),
                                      ctypes.c_int(_HOST_CPU_LOAD_INFO),
                                      ctypes.byref(info), ctypes.byref(count))
        if result != 0:
            return None
        return list(info.ticks)
    except (AttributeError, ctypes.ArgumentError):
        return None


def _cpu() -> dict[str, Any] | None:
    """User/sys/idle between two tick reads — the numbers ``top`` prints, without ``top``."""
    ticks = _cpu_ticks()
    if ticks is None:
        return None
    now = time.time()
    # A copy: `_cpu_last` is mutated below, and holding the same dict would make the delta zero
    previous = dict(_cpu_last) if _cpu_last else None
    if previous is None:
        # Two reads are the minimum for a ratio; one 200 ms gap on the first sample only.
        time.sleep(0.2)
        second = _cpu_ticks()
        if second is None:
            return None
        previous = {"ts": now, "ticks": ticks}
        ticks, now = second, time.time()
    elapsed = now - previous["ts"]
    if elapsed <= 0:
        return None
    _cpu_last.update(ts=now, ticks=ticks)
    delta = [max(0, tick - before) for tick, before in zip(ticks, previous["ticks"])]
    total = sum(delta)
    if not total:
        return None
    user, system, idle, _nice = (part / total * 100 for part in delta)
    return {"user": round(user, 1), "sys": round(system, 1), "idle": round(idle, 1),
            "percent": round(user + system, 1)}


def _load() -> list[float]:
    text = _maybe(["sysctl", "-n", "vm.loadavg"])
    numbers = [float(x) for x in re.findall(r"\d+\.\d+", text)][:3]
    if len(numbers) == 3:
        return numbers
    try:
        return [float(x) for x in os.getloadavg()]
    except OSError:
        return []


# ---------------------------------------------------------------- memory, disk, network


def _sysctl_ints(*keys: str) -> list[int | None]:
    text = _maybe(["sysctl", "-n", *keys])
    out: list[int | None] = []
    for line in text.splitlines():
        line = line.strip()
        out.append(int(line) if line.isdigit() else None)
    return out


_PAGE_RE = re.compile(r"([\w \-]+?):\s+(\d+)\.?\s*$")


def _memory() -> dict[str, Any] | None:
    memsize, pagesize = (_sysctl_ints("hw.memsize", "hw.pagesize") + [None, None])[:2]
    pages: dict[str, int] = {}
    for line in _maybe(["vm_stat"]).splitlines():
        match = _PAGE_RE.search(line)
        if match:
            pages[match.group(1).strip().lower()] = int(match.group(2))
    page = pagesize or 16384
    free_pages = pages.get("pages free", 0) + pages.get("pages speculative", 0)
    out: dict[str, Any] = {}
    if memsize:
        out["total"] = memsize
    if free_pages:
        # "Used" the way Activity Monitor and `top` use it: everything that is not free. Counting only
        # active+wired+compressor leaves the file cache out and reads ~20% low on a busy Mac.
        out["used"] = max(0, (memsize or 0) - free_pages * page)
        out["free"] = free_pages * page
        out["compressed"] = pages.get("pages occupied by compressor", 0) * page
        out["wired"] = pages.get("pages wired down", 0) * page
    swap = _maybe(["sysctl", "-n", "vm.swapusage"])
    if (match := re.search(r"total = ([\d.]+)M\s+used = ([\d.]+)M\s+free = ([\d.]+)M", swap)):
        out["swap"] = {"total": int(float(match.group(1)) * 1024 ** 2),
                       "used": int(float(match.group(2)) * 1024 ** 2),
                       "free": int(float(match.group(3)) * 1024 ** 2)}
    return out or None


def _df(path: str) -> dict[str, Any]:
    lines = [line for line in _run(["df", "-k", path]).splitlines() if line.strip()]
    if len(lines) < 2:
        raise VitalsError("disk", path)
    parts = lines[-1].split()
    try:
        used, free = int(parts[2]) * 1024, int(parts[3]) * 1024
    except (IndexError, ValueError) as exc:
        raise VitalsError("disk", path) from exc
    # APFS reports the whole container as `total`: what the user can use is used + free
    usable = used + free
    return {"path": path, "total": usable, "used": used, "free": free,
            "percent": round(used / usable * 100) if usable else 0}


def _default_iface() -> str:
    match = re.search(r"interface:\s*(\S+)", _maybe(["route", "-n", "get", "default"]))
    return match.group(1) if match else ""


def _net_counters() -> dict[str, tuple[int, int]]:
    """Per-interface ``(received, sent)`` byte totals from one ``netstat`` run.

    Only the ``<Link#>`` row of an interface carries the byte counters; the address rows below it
    repeat the packet counts with ``-`` in place of the byte columns.
    """
    counters: dict[str, tuple[int, int]] = {}
    for line in _maybe(["netstat", "-ibn"]).splitlines()[1:]:
        parts = line.split()
        link = next((i for i, token in enumerate(parts) if token.startswith("<Link#")), None)
        if len(parts) < 9 or link is None or link + 7 >= len(parts):
            continue
        try:
            counters.setdefault(parts[0].rstrip("*"), (int(parts[link + 4]), int(parts[link + 7])))
        except ValueError:
            continue
    return counters


def _net(iface: str) -> dict[str, Any]:
    counters = _net_counters()
    chosen = iface or _default_iface() or next(iter(counters), "")
    empty = {"iface": chosen, "rx_total": None, "tx_total": None, "rx": None, "tx": None}
    if chosen not in counters:
        return empty
    now = time.time()
    previous = _net_last.get(chosen)
    if previous is None:
        first = counters[chosen]
        time.sleep(0.25)
        counters = _net_counters()
        if chosen not in counters:
            return empty
        previous = {"ts": now, "rx": first[0], "tx": first[1]}
        now = time.time()
    rx, tx = counters[chosen]
    _net_last[chosen] = {"ts": now, "rx": rx, "tx": tx}
    rate_rx = rate_tx = None
    span = now - previous["ts"]
    if span >= 0.2 and rx >= previous["rx"] and tx >= previous["tx"]:
        # A counter that went backwards is a reconnect (or a wrap): report nothing, not a spike
        rate_rx = (rx - previous["rx"]) / span
        rate_tx = (tx - previous["tx"]) / span
    return {"iface": chosen, "rx_total": rx, "tx_total": tx, "rx": rate_rx, "tx": rate_tx}


# ---------------------------------------------------------------- battery, processes, docker


_BATT = re.compile(r"(\d+)%;\s*([^;]+);\s*([\d:]+)\s+remaining")
_BATT_ALT = re.compile(r"(\d+)%;\s*([^;]+);")


def _battery_present() -> bool:
    """Cached for the process: discovery runs per dashboard request and must stay cheap."""
    global _battery_seen
    if _battery_seen is None:
        _battery_seen = "InternalBattery" in _maybe(["pmset", "-g", "batt"])
    return _battery_seen


def _battery() -> dict[str, Any]:
    text = _maybe(["pmset", "-g", "batt"])
    if "InternalBattery" not in text:
        return {"present": False}
    match = _BATT.search(text) or _BATT_ALT.search(text)
    if not match:
        return {"present": True, "percent": None, "state": "", "remaining": ""}
    out: dict[str, Any] = {"present": True, "percent": int(match.group(1)),
                           "state": match.group(2).strip(),
                           "remaining": match.group(3).strip() if match.lastindex and match.lastindex >= 3 else "",
                           "ac": "AC Power" in text}
    detail = _maybe(["ioreg", "-r", "-c", "AppleSmartBattery", "-w0"])
    if (found := re.search(r'"CycleCount"\s*=\s*(\d+)', detail)):
        out["cycles"] = int(found.group(1))
    if (found := re.search(r'"MaxCapacity"\s*=\s*(\d+)', detail)):
        out["health"] = int(found.group(1))
    return out


def _processes(limit: int) -> tuple[int, list[dict[str, Any]]]:
    """``(total, top rows)``: `comm` stays the last column, or ps truncates it to 16 characters."""
    text = _maybe(["ps", "-A", "-o", "pcpu=,pmem=,comm=", "-r"])
    rows: list[dict[str, Any]] = []
    total = 0
    for line in text.splitlines():
        parts = line.split(None, 2)
        if len(parts) < 3 or not parts[2].strip():
            continue
        total += 1
        if len(rows) >= limit:
            continue
        try:
            cpu, mem = float(parts[0]), float(parts[1])
        except ValueError:
            continue
        command = parts[2].strip()
        rows.append({"cpu": cpu, "mem": mem, "command": command,
                     "name": command.rsplit("/", 1)[-1]})
    return total, rows


def _docker() -> dict[str, Any] | None:
    text = _maybe(["docker", "info", "--format",
                   "{{.ContainersRunning}} {{.ContainersPaused}} {{.ContainersStopped}} {{.Images}}"],
                  timeout=DOCKER_TIMEOUT)
    parts = text.split()
    if len(parts) < 4:
        return None
    try:
        running, paused, stopped, images = (int(x) for x in parts[:4])
    except ValueError:
        return None
    return {"running": running, "paused": paused, "stopped": stopped, "images": images}


# ---------------------------------------------------------------- one sample


def _collect(cfg: dict[str, Any]) -> dict[str, Any]:
    now = time.time()
    sample: dict[str, Any] = {"ts": now}
    sample["cpu"] = _cpu()
    sample["load"] = _load()
    sample["cores"] = (_sysctl_ints("hw.ncpu") or [None])[0]
    sample["mem"] = _memory()
    try:
        sample["disk"] = _df(cfg["disk_path"])
    except VitalsError:
        sample["disk"] = None
    sample["net"] = _net(cfg["iface"])
    sample["battery"] = _battery() if _battery_present() else {"present": False}
    total, rows = _processes(cfg["processes"])
    sample["processes"] = total
    sample["top"] = rows
    sample["docker"] = _docker() if cfg["docker"] else None
    boot = (_sysctl_ints("kern.boottime") or [None])[0]
    uptime = _boot_time()
    if uptime:
        sample["uptime"] = max(0, int(now - uptime))
        sample["boot_at"] = uptime
    return sample


def _boot_time() -> int | None:
    text = _maybe(["sysctl", "-n", "kern.boottime"])
    match = re.search(r"sec = (\d+)", text)
    return int(match.group(1)) if match else None


def sample(*, force: bool = False) -> dict[str, Any]:
    """The whole machine, cached for ``interval`` seconds: eight cards cost one collection."""
    cfg = load_config()
    ttl = max(1, int(cfg["interval"]))
    now = time.time()
    with _lock:
        cached = _cache["data"]
        if not force and cached is not None and now - _cache["ts"] < ttl:
            return cached
    data = _collect(cfg)
    with _lock:
        _cache["ts"] = time.time()
        _cache["data"] = data
    return data


def invalidate() -> None:
    """A new config (path, interface, docker on/off) must not be answered from the old cache."""
    with _lock:
        _cache["ts"] = 0.0
        _cache["data"] = None


# ---------------------------------------------------------------- formatting


def _human_bytes(value: float | int | None) -> str:
    if value is None:
        return "—"
    size = float(value)
    for cut, unit in ((1024 ** 4, "T"), (1024 ** 3, "G"), (1024 ** 2, "M"), (1024, "K")):
        if abs(size) >= cut:
            return f"{size / cut:.1f}{unit}"
    return f"{size:.0f}B"


def _rate(value: float | None) -> str:
    if value is None:
        return "—"
    if value < 1024:
        return f"{value:.0f} B/s"
    return f"{_human_bytes(value)}/s"


def _duration(seconds: float | None) -> str:
    if seconds is None:
        return "—"
    total = int(seconds)
    days, rest = divmod(total, 86400)
    hours, rest = divmod(rest, 3600)
    minutes = rest // 60
    if days:
        return f"{days}d {hours}h"
    if hours:
        return f"{hours}h {minutes}m"
    return f"{minutes}m"


# Public names for the adapter: the formatting is part of what a card shows, not an implementation
# detail of this module.
human_bytes = _human_bytes
rate_text = _rate
duration_text = _duration
