# Vitals, a Y-Hub plugin

The machine Y-Hub runs on, as **eight wall cards**: CPU, memory, disk, network, battery, uptime,
top processes and Docker. This is the data a network dashboard cannot have and a cloud agent would
need an agent for — the app is already on the box.

```bash
yhub plugin install vitals
yhub vitals                 # every section, human readable
yhub vitals network         # one section
yhub vitals -j              # the HTTP body
```

The panel at `/?tool=vitals` adds what a wall cell cannot: live sparklines (the panel keeps its own
ring buffer, the wall has no history), top processes, and the settings that shape the sample.

## Cards

| Card | Shows | Default poll |
| --- | --- | --- |
| `vitals.cpu` | user+sys %, 1-minute load, cores, the user/sys/idle split | 15 s |
| `vitals.memory` | used / total, free, compressed, swap, wired | 15 s |
| `vitals.disk` | the mount you pick: used, free, percentage | 60 s |
| `vitals.network` | download / upload rate (delta between two samples), totals | 15 s |
| `vitals.battery` | charge, state, cycles, time remaining, health | 120 s |
| `vitals.system` | uptime, process count, swap, load 1/5/15 | 60 s |
| `vitals.processes` | top N by CPU, with CPU and memory share | 15 s |
| `vitals.docker` | running / stopped / images, when the CLI answers | 120 s |

Each one is a normal wall cell: hide it, resize it, drag it into a frame.

## No `psutil`, no `top`

The host has no `psutil` and a plugin must not add a dependency to it, so everything comes from what
macOS ships. The interesting part is what is **not** used:

* **not `top`** — one call costs about a second; a panel polling every 3 s would burn a core to
  measure an idle machine. CPU comes from `host_statistics(HOST_CPU_LOAD_INFO)` through `ctypes`:
  the same cumulative tick counters `top` reads, one syscall, exact user/sys/idle deltas.
* `sysctl` for memory size, page size, cores, load average, swap and boot time
* `vm_stat` for pages; "used" is `total − free`, the way Activity Monitor and `top` count it
* `df -k` for the disk (APFS reports the whole container as total, so the card divides by used+free)
* `netstat -ibn` for byte counters — a rate needs two samples, and the first sample in a process
  waits 250 ms rather than showing "—"
* `pmset -g batt` (+ `ioreg` for cycles/health) for the battery
* `ps -A -o pcpu=,pmem=,comm= -r` for processes (`comm` must stay the last column, or ps truncates it)
* `docker info --format` for container counts

Every command runs with `LC_ALL=C` (the text being parsed never depends on the user's locale) and a
timeout (a hung `ps` must not hang the wall). One sample is cached for `interval` seconds, so eight
cards cost one collection (~0.15 s).

**macOS only for now.** On another platform the plugin declares no cards and says so in its status;
a Linux port would parse `/proc/stat`, `/proc/meminfo`, `/proc/net/dev` and
`/sys/class/power_supply` instead.

## Settings (`~/.yhub/vitals.json`)

| Key | Default | Meaning |
| --- | --- | --- |
| `interval` | `3` | seconds one sample is reused for (the panel polls this, 1–60) |
| `disk_path` | `/` | the mount to watch, e.g. `/Volumes/Data` |
| `iface` | `""` | network interface; empty = the default route |
| `docker` | `true` | count containers and images |
| `processes` | `5` | how many top processes to collect (1–12) |

`yhub vitals` and the cards read the same file the panel writes; `GET/POST /api/vitals/config`.

## Files

| File | What it is |
| --- | --- |
| `plugin.json` | the declaration: id, `@key` name/description, faces, `presentation.panel` |
| `plugin.py` | code hooks (`ready`/`status`/`tiles`), the routes, the CLI, and what each card says |
| `vitals_impl.py` | host-free: the sample, the parsers, the formatting |
| `locales/{en,zh-CN}.json` | this plugin's own strings, registered as `plugins.vitals.*` |
| `panel/index.html` | one self-contained screen with live sparklines; no build step |

One honest caveat: the collection itself shows up in the top-process list (it runs `ps` and reads
`vm_stat`), and the very first sample of a process is ~0.5 s slower because CPU and network rates
need two readings.
