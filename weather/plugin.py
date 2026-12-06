"""Weather adapter (third-party plugin): one wall cell per configured location.

The plugin declares three of the host's faces and they all read the same config:

* ``faces.routes`` — ``/api/weather`` (one location), ``/api/weather/config`` and
  ``/api/weather/search`` + ``/api/weather/locations`` (the panel's "add a place" flow)
* ``faces.cli``    — ``yhub weather now | forecast | search | list | add | remove``
* ``presentation.tiles`` via ``TOOL_META["tiles"]`` — **one cell per location**, produced from
  ``weather.json`` at discovery time (this is the hook that lets a plugin declare N cells; a static
  list in ``plugin.json`` cannot)

Rootless: open-meteo is free and needs no key, so there is nothing to configure before it works —
``yhub weather add 北京`` is enough (the place is looked up; coordinates only pin a same-named one).
"""

from __future__ import annotations

import importlib.util
import json
import pathlib
import sys

from yhub.plugin_api import ToolError, clip, err, lang as ui_lang, ok, translator

_HERE = pathlib.Path(__file__).resolve().parent


def _load_impl(name: str):
    """Execute ``<name>.py`` from this plugin directory — always the file that is on disk now.

    A plain ``import`` would hand back whatever module is already in ``sys.modules``. The host
    re-executes ``plugin.py`` when the plugin is reinstalled or updated while it runs
    (``restart_required: false``), so ``plugin.py`` would be the new code while its helper module
    stayed the copy the restarted-nothing process loaded at startup — nil handlers, or a message that
    blames the network for an ``AttributeError``. Loading by path under this plugin's own module name
    keeps both halves from the same install.
    """
    spec = importlib.util.spec_from_file_location(f"yhub_plugin_{name}", _HERE / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


W = _load_impl("weather_impl")

t = translator("weather")

#: WMO code → localized text, built with **literal** keys: a `t(variable)` call cannot be checked
#: against the catalogs statically, and `scripts/verify-i18n.py` (rightly) rejects it.
WMO_LABEL = {
    0: t("wmo.clear"), 1: t("wmo.mainly_clear"), 2: t("wmo.partly_cloudy"), 3: t("wmo.overcast"),
    45: t("wmo.fog"), 48: t("wmo.rime"),
    51: t("wmo.drizzle"), 53: t("wmo.drizzle"), 55: t("wmo.drizzle"),
    56: t("wmo.freezing_drizzle"), 57: t("wmo.freezing_drizzle"),
    61: t("wmo.rain"), 63: t("wmo.rain"), 65: t("wmo.rain"),
    66: t("wmo.freezing_rain"), 67: t("wmo.freezing_rain"),
    71: t("wmo.snow"), 73: t("wmo.snow"), 75: t("wmo.snow"), 77: t("wmo.snow_grains"),
    80: t("wmo.showers"), 81: t("wmo.showers"), 82: t("wmo.showers"),
    85: t("wmo.snow_showers"), 86: t("wmo.snow_showers"),
    95: t("wmo.thunderstorm"), 96: t("wmo.thunderstorm"), 99: t("wmo.thunderstorm"),
}
UNKNOWN_LABEL = t("wmo.unknown")


def _label(code: object) -> str:
    return WMO_LABEL.get(code if isinstance(code, int) else -1, UNKNOWN_LABEL)


def _geo_lang() -> str:
    """open-meteo's own language code for place names (it answers ``上海`` for ``上海`` and ``Shanghai``)."""
    return "zh" if ui_lang().lower().startswith("zh") else "en"


def _places(query: str, count: int = 8) -> list[dict]:
    """Geocode in the UI language, with one retry in the other one.

    The gazetteer indexes names **per language**: ``上海`` is unknown to the English index and
    ``Shanghai`` to the Chinese one, so a single-language lookup would tell a user "no such place"
    about a city that is right there. A dead geocoder stays a message, never a traceback.
    """
    if not (query or "").strip():
        return []
    lang = _geo_lang()
    try:
        found = W.geocode(query, count=count, language=lang)
        if found:
            return found
        return W.geocode(query, count=count, language="en" if lang == "zh" else "zh")
    except Exception:  # noqa: BLE001
        raise ToolError(t("err.geocode"), hint=t("err.geocode_hint"))


def _field(payload: object, key: str):
    """One field of a route body: FastAPI hands over a model, a direct call hands over a dict."""
    if isinstance(payload, dict):
        return payload.get(key)
    return getattr(payload, key, None)


# ---------------------------------------------------------------- declarations


def _status() -> str:
    cfg = W.load()
    if not cfg["locations"]:
        return t("status.none")
    return t("status.ready", count=len(cfg["locations"]))


def _tiles() -> list[dict]:
    """One cell per location: the producer the host calls on every discovery pass."""
    cfg = W.load()
    tiles = []
    for i, loc in enumerate(cfg["locations"]):
        tiles.append({
            "id": f"weather.{loc['id']}",
            "zone": "status",
            "order": 60 + i,
            "title": loc["name"][:16],       # the location's own name: user data, never translated
            "source": f"weather:{loc['id']}",
            "stale_after": 2700,
            "refresh": 120,
            "href": "/?tool=weather",
            "group": "weather",
            "critical": False,
            "enabled": True,
            "params": {"location": loc["id"]},
            "fetch": _fetch_tiles,
            "span": "md",
            "page": 1,
        })
    return tiles



#: The wall card draws itself: a hero (icon + temperature + condition), one facts line, and the next
#: 24 hours as a tiny curve. It is one self-contained HTML file — no network, no host API — and gets its
#: numbers from ``embed.data`` over ``postMessage`` (see the host's docs/plugin-trust.md).
#: Sized for a card body (~100 px): three short lines, no scrolling.
HERO = """<!doctype html><meta charset="utf-8">
<style>
  :root { color-scheme: dark light; }
  * { box-sizing: border-box; }
  body {
    margin: 0; padding: 2px 1px 0; color: #e6e8ea; background: transparent;
    font: 12px/1.35 system-ui, -apple-system, "PingFang SC", sans-serif;
    -webkit-font-smoothing: antialiased; overflow: hidden;
    display: flex; flex-direction: column; height: 100vh;
  }
  body.light { color: #14181d; }
  .hero { display: flex; align-items: baseline; gap: 7px; }
  .icon { font-size: 22px; line-height: 1; }
  .temp { font-size: 30px; font-weight: 300; letter-spacing: -1px; font-variant-numeric: tabular-nums; }
  .cond { color: #93a0ad; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  body.light .cond, body.light .facts { color: #5c6773; }
  .facts {
    margin-top: 2px; color: #93a0ad; font-size: 11.5px; white-space: nowrap;
    overflow: hidden; text-overflow: ellipsis;
  }
  .facts b { font-weight: 600; color: inherit; }
  .curve { display: block; width: 100%; flex: 1 1 auto; min-height: 20px; margin-top: 6px; }
  .curve path { fill: none; stroke: currentColor; stroke-width: 1.5; opacity: .55; vector-effect: non-scaling-stroke; }
  .curve circle { fill: currentColor; opacity: .8; }
</style>
<div class="hero"><span class="icon" id="icon">·</span><span class="temp" id="temp">—</span><span class="cond" id="cond"></span></div>
<div class="facts" id="facts"></div>
<svg class="curve" id="curve" viewBox="0 0 120 22" preserveAspectRatio="none" aria-hidden="true"></svg>
<script>
  const $ = (id) => document.getElementById(id)
  const paint = (msg) => {
    const d = msg.data || {}
    document.body.classList.toggle('light', msg.theme === 'light')
    $('icon').textContent = d.icon || '·'
    $('temp').textContent = d.temp == null ? '—' : Math.round(d.temp) + '°'
    $('cond').textContent = d.text || ''
    const L = d.labels || {}
    $('facts').innerHTML = [
      d.hi != null ? (L.hi || 'H') + ' <b>' + Math.round(d.hi) + '°</b>' : '',
      d.lo != null ? (L.lo || 'L') + ' <b>' + Math.round(d.lo) + '°</b>' : '',
      d.feels != null ? (L.feels || 'feels') + ' <b>' + Math.round(d.feels) + '°</b>' : '',
      d.humidity != null ? (L.humidity || 'humidity') + ' <b>' + d.humidity + '%</b>' : '',
    ].filter(Boolean).join(' · ')
    const hours = Array.isArray(d.hours) ? d.hours.filter((v) => typeof v === 'number') : []
    const svg = $('curve')
    svg.innerHTML = ''
    if (hours.length < 3) return
    const min = Math.min(...hours), max = Math.max(...hours), span = max - min || 1
    const step = 120 / (hours.length - 1)
    const pts = hours.map((v, i) => [i * step, 20 - ((v - min) / span) * 18])
    const line = pts.map((p, i) => (i ? 'L' : 'M') + p[0].toFixed(1) + ' ' + p[1].toFixed(1)).join(' ')
    svg.innerHTML = '<path d="' + line + '"/><circle cx="' + pts[0][0] + '" cy="' + pts[0][1]
      + '" r="1.6"/><circle cx="' + pts[pts.length - 1][0] + '" cy="' + pts[pts.length - 1][1] + '" r="1.6"/>'
  }
  addEventListener('message', (event) => {
    const msg = event.data
    if (!msg || msg.type !== 'yhub:cell') return
    paint(msg)
  })
</script>
"""


def _hero(data: dict, loc: dict, unit: str) -> dict:
    """The card's own drawing payload: numbers only, the HTML adds the styling."""
    now, today = data["now"], (data["days"] or [{}])[0]
    hours = [h["temp"] for h in (data.get("hours") or []) if isinstance(h.get("temp"), (int, float))]
    return {
        "name": loc["name"],
        "icon": W.wmo_emoji(now["code"]),
        "text": _label(now["code"]),
        "temp": now["temp"],
        "feels": now.get("apparent"),
        "humidity": now.get("humidity"),
        "hi": today.get("hi"),
        "lo": today.get("lo"),
        "hours": hours[:24],
        "unit": unit,
        "labels": {"hi": t("hero.hi"), "lo": t("hero.lo"), "feels": t("hero.feels"),
                   "humidity": t("hero.humidity")},
    }


TOOL_META = {"ready": lambda: True, "status": _status, "tiles": _tiles}


# ---------------------------------------------------------------- cells


def _fetch_tiles(specs: list[dict]) -> dict:
    """`{cell_id: outcome}` for the whole batch; one failure is one cell's problem, never the batch."""
    cfg = W.load()
    by_id = {loc["id"]: loc for loc in cfg["locations"]}
    out: dict[str, dict] = {}
    for spec in specs:
        loc_id = str((spec.get("params") or {}).get("location") or "")
        loc = by_id.get(loc_id)
        if loc is None:
            out[spec["id"]] = err(t("err.unknown_location", id=loc_id),
                                  t("err.unknown_location_hint"))
            continue
        try:
            data = W.fetch(loc)
        except Exception:  # noqa: BLE001 — a network failure is this cell's status, not an exception
            out[spec["id"]] = err(t("err.fetch"), t("err.fetch_hint"))
            continue
        now, today = data["now"], (data["days"] or [{}])[0]
        unit = cfg["unit"]
        # The hero already shows the current temperature and condition, so the card's summary line (the
        # subtitle) says something else: today's range and the condition word.
        summary = t(
            "cell.header",
            text=_label(now["code"]),
            hi=W.temp(today.get("hi"), unit),
            lo=W.temp(today.get("lo"), unit),
        )
        detail = [
            {"text": t("cell.detail.day",
                       date=day["date"][5:],
                       text=_label(day["code"]),
                       hi=W.temp(day["hi"], unit),
                       lo=W.temp(day["lo"], unit),
                       pop=day["pop"] if day.get("pop") is not None else "—")}
            for day in data["days"][1:4]
        ]
        # The card draws itself: the hero HTML plus the numbers it needs. `blocks` stay for the
        # tooltip / the trend series the wall keeps from the first metric, `detail` for the failure-free
        # fallback text when a host ignores `embed`.
        out[spec["id"]] = ok(clip(summary, 80), detail=detail, updated_at=None,
                             blocks=[{"label": t("cell.block.temp"), "value": W.temp(now["temp"], unit)},
                                     {"label": t("cell.block.hi"), "value": W.temp(today.get("hi"), unit)},
                                     {"label": t("cell.block.lo"), "value": W.temp(today.get("lo"), unit)}],
                             embed={"html": HERO, "data": _hero(data, loc, unit)})
    return out


# ---------------------------------------------------------------- routes


def _pick(location: str | None) -> dict:
    """The location to read: by id/name when configured, otherwise geocoded on the spot.

    The fallback is what makes `yhub weather now 北京` work before anything is added — a read never
    writes the config, so looking a city up cannot grow the wall by accident.
    """
    cfg = W.load()
    if not location:
        if not cfg["locations"]:
            raise ToolError(t("status.none"), hint=t("err.config_hint"))
        return cfg["locations"][0]
    for loc in cfg["locations"]:
        if loc["id"] == location or loc["name"] == location:
            return loc
    found = _places(location, count=1)
    if not found:
        raise ToolError(t("err.unknown_location", id=location), hint=t("err.unknown_location_hint"))
    try:
        return W.make_location(found[0]["name"], found[0]["lat"], found[0]["lon"])
    except (TypeError, ValueError):
        raise ToolError(t("err.unknown_location", id=location), hint=t("err.unknown_location_hint"))


def _config_get() -> dict:
    cfg = W.load()
    return {"ok": True, "config": cfg, "path": str(W.config_path())}


def _config_save(payload: dict | None = None) -> dict:
    """Accept `{unit, locations}`; a location is `{name, lat, lon}` (id is derived from the name)."""
    cfg = W.load()
    unit = _field(payload, "unit")
    raw = _field(payload, "locations")
    if unit in ("c", "f"):
        cfg["unit"] = unit
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            raise ToolError(t("err.config"), hint=t("err.config_hint"))
    if isinstance(raw, list):
        locations = []
        for item in raw:
            if not isinstance(item, dict):
                raise ToolError(t("err.config"), hint=t("err.config_hint"))
            try:
                locations.append(W.make_location(item.get("name"), item.get("lat"), item.get("lon"),
                                                 loc_id=item.get("id")))
            except (TypeError, ValueError):
                raise ToolError(t("err.config"), hint=t("err.config_hint"))
        cfg["locations"] = locations
    W.save(cfg)
    return {"ok": True, "config": W.load(), "path": str(W.config_path())}


def _search(q: str) -> dict:
    """Place search for the panel's "add a location" box; an empty list is a normal answer."""
    return {"ok": True, "query": q, "results": _places(q)}


def _location_add(payload: dict | None = None) -> dict:
    """Add one place: coordinates from a search result, or just a name this plugin geocodes itself."""
    name = str(_field(payload, "name") or "").strip()
    lat, lon = _field(payload, "lat"), _field(payload, "lon")
    region = ""
    if lat is None or lon is None:
        if not name:
            raise ToolError(t("err.config"), hint=t("err.config_hint"))
        found = _places(name, count=1)
        if not found:
            raise ToolError(t("search.none", q=name), hint=t("search.hint"))
        lat, lon, region = found[0]["lat"], found[0]["lon"], found[0]["region"]
    try:
        loc = W.make_location(name, lat, lon)
    except (TypeError, ValueError):
        raise ToolError(t("err.config"), hint=t("err.config_hint"))
    cfg = W.save(W.add_location(W.load(), loc))
    return {"ok": True, "location": loc, "region": region, "config": cfg,
            "path": str(W.config_path())}


def _location_remove(location: str) -> dict:
    cfg, removed = W.drop_location(W.load(), location)
    if not removed:
        raise ToolError(t("err.unknown_location", id=location), hint=t("err.unknown_location_hint"))
    return {"ok": True, "removed": location, "config": W.save(cfg),
            "path": str(W.config_path())}


def _forecast(location: str | None = None) -> dict:
    loc = _pick(location)
    try:
        data = W.fetch(loc)
    except Exception:
        raise ToolError(t("err.fetch"), hint=t("err.fetch_hint"))
    unit = W.load()["unit"]
    for day in data["days"]:
        day["text"] = _label(day["code"])
        day["icon"] = W.wmo_emoji(day["code"])
    for hour in data["hours"]:
        hour["icon"] = W.wmo_emoji(hour["code"])
    for key in ("temp", "apparent"):
        if data["now"].get(key) is not None:
            data["now"][key] = round(data["now"][key]) if unit == "c" else round(data["now"][key] * 9 / 5 + 32)
    data["now"]["text"] = _label(data["now"]["code"])
    data["now"]["icon"] = W.wmo_emoji(data["now"]["code"])
    data["unit"] = W.unit_label(unit)
    return {"ok": True, **data}


# ---------------------------------------------------------------- CLI


def _cli_now(location: str = "") -> int:
    data = _forecast(location or None)
    now = data["now"]
    print(t(
        "cli.now_line",
        name=data["location"]["name"],
        temp=f"{now['temp']}{data['unit']}",
        icon=now["icon"],
        text=now["text"],
        humidity=now["humidity"],
        wind=now["wind"],
    ))
    return 0


def _cli_forecast(location: str = "") -> int:
    data = _forecast(location or None)
    print(data["location"]["name"])
    for day in data["days"]:
        print(t(
            "cli.day_line",
            date=day["date"],
            icon=day["icon"],
            text=day["text"].ljust(8),
            hi=day["hi"],
            lo=day["lo"],
            pop=day["pop"],
        ))
    return 0


def _cli_list() -> int:
    cfg = W.load()
    if not cfg["locations"]:
        print(t("status.none"))
        return 0
    for loc in cfg["locations"]:
        print(t("cli.list_line", id=loc["id"].ljust(14), name=loc["name"].ljust(12),
                lat=loc["lat"], lon=loc["lon"]))
    return 0


def _cli_search(q: str = "", json_out: bool = False) -> int:
    q = str(q or "").strip()
    if not q:
        raise ToolError(t("cli.search_usage"))
    found = _places(q)
    if json_out:
        print(json.dumps({"ok": True, "query": q, "results": found}, ensure_ascii=False, indent=2))
        return 0
    if not found:
        raise ToolError(t("search.none", q=q), hint=t("search.hint"))
    for item in found:
        print(t("cli.search_line", name=item["name"].ljust(12), region=item["region"],
                lat=item["lat"], lon=item["lon"]))
    print(t("cli.search_tip", name=found[0]["name"]))
    return 0


def _cli_add(name: str = "", lat: str = "", lon: str = "", json_out: bool = False) -> int:
    """`add <name>` looks the place up; `add <name> <lat> <lon>` keeps coordinates as typed."""
    name = str(name or "").strip()
    # argparse hands back None for an omitted optional positional (`nargs="?"`), never the default
    lat, lon = str(lat or "").strip(), str(lon or "").strip()
    region, others = "", []
    if not name:
        raise ToolError(t("cli.add_usage"))
    if not lat or not lon:
        found = _places(name)
        if not found:
            raise ToolError(t("search.none", q=name), hint=t("search.hint"))
        lat, lon, region = str(found[0]["lat"]), str(found[0]["lon"]), found[0]["region"]
        # open-meteo lists near-duplicates (same place, same preview coordinates): one line each is enough
        seen, others = {found[0]["region"]}, []
        for item in found[1:]:
            if item["region"] in seen:
                continue
            seen.add(item["region"])
            others.append(item)
        others = others[:3]
    try:
        loc = W.make_location(name, lat, lon)
    except (TypeError, ValueError):
        raise ToolError(t("err.config"), hint=t("cli.add_usage"))
    W.save(W.add_location(W.load(), loc))
    if json_out:
        print(json.dumps({"ok": True, "location": loc, "region": region},
                         ensure_ascii=False, indent=2))
        return 0
    if region:
        print(t("cli.added_where", name=loc["name"], region=region, id=loc["id"]))
    else:
        print(t("cli.added", name=loc["name"], id=loc["id"]))
    if others:
        listing = "; ".join(f"{x['name']} ({x['region']})" if x["region"] else x["name"] for x in others)
        print(t("cli.more_matches", list=listing))
    return 0


def _cli_remove(location: str = "") -> int:
    location = str(location or "").strip()
    cfg, removed = W.drop_location(W.load(), location)
    if not removed:
        raise ToolError(t("err.unknown_location", id=location), hint=t("err.unknown_location_hint"))
    W.save(cfg)
    print(t("cli.removed", id=location))
    return 0
