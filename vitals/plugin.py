"""vitals adapter (third-party plugin): the machine Y-Hub runs on, as eight wall cards.

The host has no ``psutil`` and a plugin must not add a dependency to it, so ``vitals_impl.py`` reads
what macOS already ships (``top``/``sysctl``/``df``/``netstat``/``pmset``/``ps``/``docker``) and
caches one sample for a few seconds — eight cards cost one collection.

Why this is worth being a plugin at all: it is the data a desktop app has and a network dashboard
does not. Nothing here is fetched over HTTP, nothing needs an agent on the box.
"""

from __future__ import annotations

import importlib.util
import json
import pathlib
import sys

from yhub.plugin_api import ToolError, clip, err, ok, translator

_HERE = pathlib.Path(__file__).resolve().parent


def _load_impl(name: str):
    """Execute ``<name>.py`` from this plugin directory — always the file that is on disk now."""
    spec = importlib.util.spec_from_file_location(f"yhub_plugin_{name}", _HERE / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


W = _load_impl("vitals_impl")

t = translator("vitals")

#: One wall card each, in this order. ``params.metric`` tells the producer which one to render.
METRICS = ("cpu", "memory", "disk", "network", "battery", "system", "processes", "docker")

#: Per-metric polling: the cheap-command cards move, ``df`` and ``docker info`` do not.
REFRESH = {"cpu": 15, "memory": 15, "disk": 60, "network": 15,
           "battery": 120, "system": 60, "processes": 15, "docker": 120}


def _field(payload: object, key: str):
    if isinstance(payload, dict):
        return payload.get(key)
    return getattr(payload, key, None)


# ---------------------------------------------------------------- formatting shared by cells and CLI


def _battery_state(raw: str, ac: bool) -> str:
    text = (raw or "").lower()
    if "discharg" in text:
        return t("state.discharging")
    if "finish" in text:
        return t("state.finishing")
    if "not charging" in text:
        return t("state.idle")
    if "charged" in text:
        return t("state.charged")
    if "charging" in text:
        return t("state.charging")
    return t("state.ac") if ac else t("state.unknown")


def _load_text(sample: dict) -> str:
    load = sample.get("load") or []
    return f"{load[0]:.2f}" if load else "—"


def _render(metric: str, sample: dict, cfg: dict) -> dict:
    """``{summary, blocks, detail}`` for one card. Every number is already in the sample."""
    blocks: list[dict] = []
    detail: list[str] = []
    summary = "—"

    if metric == "cpu":
        cpu = sample.get("cpu") or {}
        detail = [t("detail.cpu", user=cpu.get("user", 0), sys=cpu.get("sys", 0),
                    idle=cpu.get("idle", 0))]
        blocks = [
            {"label": t("label.cpu"), "value": f"{cpu.get('percent', '—')}%"},
            {"label": t("label.load"), "value": _load_text(sample)},
            {"label": t("label.cores"), "value": str(sample.get("cores") or "—")},
        ]
        summary = t("cell.cpu", percent=cpu.get("percent", "—"), load=_load_text(sample))

    elif metric == "memory":
        mem = sample.get("mem") or {}
        total, used = mem.get("total"), mem.get("used")
        percent = round(used / total * 100) if total and used is not None else None
        blocks = [
            {"label": t("label.used"), "value": W.human_bytes(used)},
            {"label": t("label.free"), "value": W.human_bytes(mem.get("free"))},
            {"label": t("label.compressed"), "value": W.human_bytes(mem.get("compressed"))},
        ]
        swap = mem.get("swap") or {}
        if swap.get("total"):
            detail.append(t("detail.swap", used=W.human_bytes(swap.get("used")),
                            total=W.human_bytes(swap.get("total"))))
        detail.append(t("detail.wired", wired=W.human_bytes(mem.get("wired"))))
        summary = t("cell.memory", used=W.human_bytes(used), total=W.human_bytes(total),
                    percent=percent if percent is not None else "—")

    elif metric == "disk":
        disk = sample.get("disk") or {}
        blocks = [
            {"label": t("label.used"), "value": W.human_bytes(disk.get("used"))},
            {"label": t("label.free"), "value": W.human_bytes(disk.get("free"))},
            {"label": t("label.percent"), "value": f"{disk.get('percent', '—')}%"},
        ]
        detail = [t("detail.disk", total=W.human_bytes(disk.get("total")))]
        summary = t("cell.disk", path=disk.get("path") or cfg["disk_path"],
                    percent=disk.get("percent", "—"))

    elif metric == "network":
        net = sample.get("net") or {}
        blocks = [
            {"label": t("label.down"), "value": W.rate_text(net.get("rx"))},
            {"label": t("label.up"), "value": W.rate_text(net.get("tx"))},
            {"label": t("label.received"), "value": W.human_bytes(net.get("rx_total"))},
        ]
        detail = [t("detail.net", iface=net.get("iface") or "—",
                    sent=W.human_bytes(net.get("tx_total")))]
        summary = t("cell.net", down=W.rate_text(net.get("rx")), up=W.rate_text(net.get("tx")))

    elif metric == "battery":
        battery = sample.get("battery") or {}
        if not battery.get("present"):
            summary = t("cell.battery_none")
            detail = [t("detail.battery_none")]
        else:
            state = _battery_state(battery.get("state", ""), bool(battery.get("ac")))
            blocks = [
                {"label": t("label.battery"), "value": f"{battery.get('percent', '—')}%"},
                {"label": t("label.state"), "value": state},
                {"label": t("label.cycles"), "value": str(battery.get("cycles") or "—")},
            ]
            if battery.get("remaining"):
                detail.append(t("detail.remaining", time=battery["remaining"]))
            if battery.get("health"):
                detail.append(t("detail.health", percent=battery["health"]))
            summary = t("cell.battery", percent=battery.get("percent", "—"), state=state)

    elif metric == "system":
        swap = (sample.get("mem") or {}).get("swap") or {}
        blocks = [
            {"label": t("label.uptime"), "value": W.duration_text(sample.get("uptime"))},
            {"label": t("label.processes"), "value": str(sample.get("processes") or "—")},
            {"label": t("label.swap"), "value": W.human_bytes(swap.get("used"))},
        ]
        load = sample.get("load") or []
        if len(load) == 3:
            detail.append(t("detail.load", one=f"{load[0]:.2f}", five=f"{load[1]:.2f}",
                            fifteen=f"{load[2]:.2f}"))
        summary = t("cell.system", uptime=W.duration_text(sample.get("uptime")))

    elif metric == "processes":
        rows = sample.get("top") or []
        for row in rows[:3]:
            blocks.append({"label": clip(row["name"], 18), "value": f"{row['cpu']:.0f}%"})
        for row in rows:
            detail.append(t("detail.process", name=clip(row["name"], 24), cpu=f"{row['cpu']:.1f}",
                            mem=f"{row['mem']:.1f}"))
        summary = t("cell.processes", name=clip(rows[0]["name"], 18), cpu=f"{rows[0]['cpu']:.0f}") \
            if rows else t("cell.processes_none")

    elif metric == "docker":
        docker = sample.get("docker")
        if docker is None:
            summary = t("cell.docker_missing")
            detail = [t("detail.docker_missing")]
        else:
            blocks = [
                {"label": t("label.running"), "value": str(docker["running"])},
                {"label": t("label.stopped"), "value": str(docker["stopped"])},
                {"label": t("label.images"), "value": str(docker["images"])},
            ]
            if docker.get("paused"):
                detail.append(t("detail.paused", count=docker["paused"]))
            summary = t("cell.docker", running=docker["running"], stopped=docker["stopped"])

    return {"summary": summary,
            "blocks": [b for b in blocks if b["value"] not in ("", None)],
            "detail": [{"text": line} for line in detail if line]}


# ---------------------------------------------------------------- declarations


def _status() -> str:
    if not W.supported():
        return t("status.unsupported")
    return t("status.ready", count=len(METRICS))


def _tiles() -> list[dict]:
    """Eight cards, or none at all on a platform the parsers do not know."""
    if not W.supported():
        return []
    widgets = []
    for index, metric in enumerate(METRICS):
        refresh = REFRESH[metric]
        widgets.append({
            "id": f"vitals.{metric}",
            "zone": "status",
            "order": 90 + index,
            "title": _title(metric),
            "source": f"vitals:{metric}",
            "stale_after": refresh * 4,
            "refresh": refresh,
            "href": "/?tool=vitals",
            "group": "vitals",
            "critical": False,
            "enabled": True,
            "params": {"metric": metric},
            "fetch": _fetch_tiles,
            "span": "md",
            "page": 1,
        })
    return widgets


def _title(metric: str) -> str:
    """Literal ``t()`` keys (a computed key cannot be checked against the catalogs)."""
    if metric == "cpu":
        return t("metric.cpu")
    if metric == "memory":
        return t("metric.memory")
    if metric == "disk":
        return t("metric.disk")
    if metric == "network":
        return t("metric.network")
    if metric == "battery":
        return t("metric.battery")
    if metric == "system":
        return t("metric.system")
    if metric == "processes":
        return t("metric.processes")
    return t("metric.docker")


TOOL_META = {"ready": lambda: W.supported(), "status": _status, "tiles": _tiles}


# ---------------------------------------------------------------- cells


def _explain(exc: W.VitalsError) -> tuple[str, str]:
    if exc.code == "missing":
        return t("err.missing", command=exc.detail), t("err.missing_hint")
    if exc.code == "timeout":
        return t("err.timeout", command=exc.detail), t("err.timeout_hint")
    if exc.code == "disk":
        return t("err.disk", path=exc.detail), t("err.disk_hint")
    return t("err.exec", command=exc.detail), t("err.exec_hint")


def _fetch_tiles(specs: list[dict]) -> dict:
    """One sample for the whole batch: the cards are views of the same machine."""
    out: dict[str, dict] = {}
    if not W.supported():
        for spec in specs:
            out[spec["id"]] = err(t("err.unsupported"), t("err.unsupported_hint"))
        return out
    try:
        sample = W.sample()
    except W.VitalsError as exc:
        message, hint = _explain(exc)
        for spec in specs:
            out[spec["id"]] = err(message, hint)
        return out
    cfg = W.load_config()
    for spec in specs:
        metric = str((spec.get("params") or {}).get("metric") or "")
        if metric not in METRICS:
            out[spec["id"]] = err(t("err.unknown_metric", metric=metric), t("err.unknown_metric_hint"))
            continue
        try:
            rendered = _render(metric, sample, cfg)
        except Exception:  # noqa: BLE001 — a broken card is that card's status, not the batch's
            out[spec["id"]] = err(t("err.exec", command=metric), t("err.exec_hint"))
            continue
        out[spec["id"]] = ok(clip(rendered["summary"], 80),
                            detail=rendered["detail"], blocks=rendered["blocks"] or None,
                            updated_at=None)
    return out


# ---------------------------------------------------------------- routes


def _snapshot() -> dict:
    if not W.supported():
        raise ToolError(t("err.unsupported"), hint=t("err.unsupported_hint"))
    try:
        sample = W.sample()
    except W.VitalsError as exc:
        message, hint = _explain(exc)
        raise ToolError(message, hint=hint)
    cfg = W.load_config()
    rendered = {m: _render(m, sample, cfg) for m in METRICS}
    return {"ok": True, "supported": True, "config": cfg, "path": str(W.config_path()),
            "sample": sample, "cards": rendered}


def _config_get() -> dict:
    return {"ok": True, "config": W.load_config(), "path": str(W.config_path()),
            "supported": W.supported()}


def _config_save(payload: dict | None = None) -> dict:
    raw = {key: _field(payload, key) for key in ("interval", "disk_path", "iface", "docker", "processes")}
    raw = {key: value for key, value in raw.items() if value is not None}
    saved = W.save_config({**W.load_config(), **raw})
    W.invalidate()          # a new path/interface must not be answered from the old sample
    return {"ok": True, "config": saved, "path": str(W.config_path())}


# ---------------------------------------------------------------- CLI


def _cli_show(section: str = "", json_out: bool = False) -> int:
    section = str(section or "").strip().lower()
    if section and section not in METRICS:
        raise ToolError(t("err.unknown_metric", metric=section), hint=t("err.unknown_metric_hint"))
    if not W.supported():
        raise ToolError(t("err.unsupported"), hint=t("err.unsupported_hint"))
    try:
        sample = W.sample()
    except W.VitalsError as exc:
        message, hint = _explain(exc)
        raise ToolError(message, hint=hint)
    cfg = W.load_config()
    wanted = (section,) if section else METRICS
    cards = {metric: _render(metric, sample, cfg) for metric in wanted}
    if json_out:
        print(json.dumps({"ok": True, "cards": cards, "sample": sample}, ensure_ascii=False,
                         indent=2, default=str))
        return 0
    for metric in wanted:
        card = cards[metric]
        print(t("cli.line", title=_title(metric), summary=card["summary"]))
        for block in card["blocks"]:
            print(t("cli.block", label=block["label"], value=block["value"]))
        for note in card["detail"]:
            print(t("cli.detail", text=note["text"]))
    return 0
