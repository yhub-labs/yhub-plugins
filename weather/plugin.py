"""Weather adapter (third-party plugin): one wall cell per configured location.

The plugin declares three of the host's faces and they all read the same config:

* ``faces.routes`` — ``/api/weather`` (one location) and ``/api/weather/config``
* ``faces.cli``    — ``yhub weather now | forecast | list | add | remove``
* ``presentation.tiles`` via ``TOOL_META["tiles"]`` — **one cell per location**, produced from
  ``weather.json`` at discovery time (this is the hook that lets a plugin declare N cells; a static
  list in ``plugin.json`` cannot)

Rootless: open-meteo is free and needs no key, so there is nothing to configure before it works —
``yhub weather add 北京 39.90 116.40`` is enough.
"""

from __future__ import annotations

import json
import pathlib
import sys

from yhub.plugin_api import ToolError, clip, err, ok, translator

_HERE = str(pathlib.Path(__file__).resolve().parent)
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import weather_impl as W  # noqa: E402  (after the sys.path bootstrap)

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
            "stale_after": 3600,
            "refresh": 900,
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
        summary = t(
            "cell.summary",
            temp=W.temp(now["temp"], unit),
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
        out[spec["id"]] = ok(clip(summary, 80), detail=detail, updated_at=None)
    return out


# ---------------------------------------------------------------- routes


def _pick(location: str | None) -> dict:
    cfg = W.load()
    if not cfg["locations"]:
        raise ToolError(t("status.none"), hint=t("err.config_hint"))
    if not location:
        return cfg["locations"][0]
    for loc in cfg["locations"]:
        if loc["id"] == location or loc["name"] == location:
            return loc
    raise ToolError(t("err.unknown_location", id=location), hint=t("err.unknown_location_hint"))


def _config_get() -> dict:
    cfg = W.load()
    return {"ok": True, "config": cfg, "path": str(W.config_path())}


def _config_save(payload: dict | None = None) -> dict:
    """Accept `{unit, locations}`; a location is `{name, lat, lon}` (id is derived from the name)."""
    payload = payload if isinstance(payload, dict) else {}
    cfg = W.load()
    unit = payload.get("unit")
    if unit in ("c", "f"):
        cfg["unit"] = unit
    raw = payload.get("locations")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            raise ToolError(t("err.config"), hint=t("err.config_hint"))
    if isinstance(raw, list):
        cfg["locations"] = raw
    saved = W.save(W.load() if raw is None and unit in ("c", "f") else cfg)
    return {"ok": True, "config": W.load(), "path": str(W.config_path()), "saved": saved}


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


def _cli_add(name: str, lat: str = "", lon: str = "") -> int:
    if not lat or not lon:
        raise ToolError(t("err.config"), hint="Usage: yhub weather add <name> <lat> <lon>")
    cfg = W.load()
    loc = {"id": W.slug(name)[:32], "name": name[:40],
           "lat": round(float(lat), 4), "lon": round(float(lon), 4)}
    cfg["locations"] = [x for x in cfg["locations"] if x["id"] != loc["id"]] + [loc]
    W.save(cfg)
    print(t("cli.added", name=loc["name"], id=loc["id"]))
    return 0


def _cli_remove(location: str) -> int:
    cfg = W.load()
    keep = [x for x in cfg["locations"] if x["id"] != location and x["name"] != location]
    if len(keep) == len(cfg["locations"]):
        raise ToolError(t("err.unknown_location", id=location), hint=t("err.unknown_location_hint"))
    cfg["locations"] = keep
    W.save(cfg)
    print(t("cli.removed", id=location))
    return 0
