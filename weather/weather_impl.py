"""Weather plugin implementation: config file, open-meteo reads, WMO code → text/icon.

Kept out of ``plugin.py`` so the adapter file stays a thin declaration (the same split the
installed plugins use, e.g. ``memos_impl.py``). Only the standard library and ``requests`` are
needed — open-meteo is free and needs no key.
"""

from __future__ import annotations

import json
import os
import pathlib
from typing import Any

import requests

CONFIG_NAME = "weather.json"
API = "https://api.open-meteo.com/v1/forecast"
#: Place search: same free open-meteo family, so "add a location" needs no coordinates typed by hand.
GEO = "https://geocoding-api.open-meteo.com/v1/search"
TIMEOUT = 8

#: WMO weather interpretation codes → (locale key, emoji). One table for text, icon and the panel.
WMO: dict[int, tuple[str, str]] = {
    0: ("wmo.clear", "☀️"), 1: ("wmo.mainly_clear", "🌤️"), 2: ("wmo.partly_cloudy", "⛅"),
    3: ("wmo.overcast", "☁️"), 45: ("wmo.fog", "🌫️"), 48: ("wmo.rime", "🌫️"),
    51: ("wmo.drizzle", "🌦️"), 53: ("wmo.drizzle", "🌦️"), 55: ("wmo.drizzle", "🌦️"),
    56: ("wmo.freezing_drizzle", "🌧️"), 57: ("wmo.freezing_drizzle", "🌧️"),
    61: ("wmo.rain", "🌧️"), 63: ("wmo.rain", "🌧️"), 65: ("wmo.rain", "🌧️"),
    66: ("wmo.freezing_rain", "🌧️"), 67: ("wmo.freezing_rain", "🌧️"),
    71: ("wmo.snow", "🌨️"), 73: ("wmo.snow", "🌨️"), 75: ("wmo.snow", "❄️"),
    77: ("wmo.snow_grains", "🌨️"),
    80: ("wmo.showers", "🌦️"), 81: ("wmo.showers", "🌦️"), 82: ("wmo.showers", "⛈️"),
    85: ("wmo.snow_showers", "🌨️"), 86: ("wmo.snow_showers", "🌨️"),
    95: ("wmo.thunderstorm", "⛈️"), 96: ("wmo.thunderstorm", "⛈️"), 99: ("wmo.thunderstorm", "⛈️"),
}

#: First run has **no** location on purpose: a default city would be a guess (and its name would be a
#: Chinese literal in code, which `scripts/verify-i18n.py` rejects). `status` says what to do instead.
DEFAULT: dict[str, Any] = {"unit": "c", "locations": []}


def config_dir() -> pathlib.Path:
    """The host's config root, same lookup order as the host (`YHUB_SETTINGS_FILE` > `YHUB_CONFIG_DIR` > `~/.yhub`)."""
    explicit = os.environ.get("YHUB_SETTINGS_FILE", "").strip()
    if explicit:
        return pathlib.Path(explicit).expanduser().parent
    raw = os.environ.get("YHUB_CONFIG_DIR", "").strip()
    if raw:
        return pathlib.Path(raw).expanduser()
    return pathlib.Path.home() / ".yhub"


def config_path() -> pathlib.Path:
    return config_dir() / CONFIG_NAME


def slug(text: str, fallback: str = "x") -> str:
    """A stable cell-id suffix: ASCII kept (readable), anything else gets a short hash of the name.

    Falling back to one constant for every non-ASCII name would collide — `上海` and `北京` would both
    become `place`, and one of them would silently overwrite the other.
    """
    import hashlib
    import re

    raw = (text or "").strip()
    ascii_part = re.sub(r"[^a-z0-9-]+", "-", raw.lower()).strip("-")
    if ascii_part:
        return ascii_part
    digest = hashlib.sha1(raw.encode("utf-8")).hexdigest()[:6]
    return f"{fallback}-{digest}"  # same convention as the host (`x-<hash>`)


def make_location(name: Any, lat: Any, lon: Any, *, loc_id: Any = None) -> dict[str, Any]:
    """One validated location; raises ``ValueError`` when the coordinates are not usable numbers.

    One constructor for every entry point (config file, HTTP body, CLI) so a place added from the panel
    and one added from ``yhub weather add`` are the same shape and therefore the same wall cell.
    """
    lat_f, lon_f = float(lat), float(lon)
    if not (-90 <= lat_f <= 90) or not (-180 <= lon_f <= 180):
        raise ValueError(f"coordinates out of range: {lat_f}, {lon_f}")
    clean = str(name or "").strip() or f"{lat_f:.2f},{lon_f:.2f}"
    return {
        "id": slug(str(loc_id or clean))[:32],
        "name": clean[:40],
        "lat": round(lat_f, 4),
        "lon": round(lon_f, 4),
    }


def load() -> dict[str, Any]:
    path = config_path()
    if not path.exists():
        return {"unit": DEFAULT["unit"], "locations": []}
    try:
        raw = json.loads(path.read_text())
    except (OSError, ValueError):
        return {"unit": DEFAULT["unit"], "locations": []}
    unit = raw.get("unit") if raw.get("unit") in ("c", "f") else DEFAULT["unit"]
    locations = []
    for item in raw.get("locations") or []:
        if not isinstance(item, dict):
            continue
        try:
            locations.append(make_location(item.get("name"), item["lat"], item["lon"],
                                           loc_id=item.get("id")))
        except (KeyError, TypeError, ValueError):
            continue
    return {"unit": unit, "locations": locations}


def add_location(cfg: dict[str, Any], loc: dict[str, Any]) -> dict[str, Any]:
    """Add ``loc``, or replace the location it shares an id with (in place, order kept)."""
    locations = list(cfg.get("locations") or [])
    for i, existing in enumerate(locations):
        if existing["id"] == loc["id"]:
            locations[i] = loc
            break
    else:
        locations.append(loc)
    return {**cfg, "locations": locations}


def drop_location(cfg: dict[str, Any], key: str) -> tuple[dict[str, Any], bool]:
    """Remove by id or by display name; the flag says whether anything was removed."""
    kept = [x for x in cfg.get("locations") or [] if key not in (x["id"], x["name"])]
    return {**cfg, "locations": kept}, len(kept) != len((cfg.get("locations") or []))


def save(cfg: dict[str, Any]) -> dict[str, Any]:
    path = config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n")
    return cfg


def unit_label(unit: str) -> str:
    return "°F" if unit == "f" else "°C"


def temp(value: float | None, unit: str) -> str:
    if value is None:
        return "—"
    shown = value * 9 / 5 + 32 if unit == "f" else value
    return f"{round(shown)}{unit_label(unit)}"


def wmo_text(code: Any) -> str:
    key, emoji = WMO.get(int(code) if isinstance(code, (int, float)) else -1, ("wmo.unknown", "🌡️"))
    return key


def wmo_emoji(code: Any) -> str:
    return WMO.get(int(code) if isinstance(code, (int, float)) else -1, ("wmo.unknown", "🌡️"))[1]


def geocode(query: str, *, count: int = 8, language: str = "en") -> list[dict[str, Any]]:
    """Search places by name: ``[{name, region, lat, lon}]``, best match first.

    ``language`` decides the names open-meteo returns (``"zh"`` answers ``上海`` for both ``上海`` and
    ``Shanghai``), so the caller passes the UI language. Raises ``requests`` errors upward — the caller
    turns them into its own message.
    """
    text = (query or "").strip()
    if not text:
        return []
    resp = requests.get(
        GEO,
        params={"name": text, "count": max(1, min(int(count), 20)),
                "language": language or "en", "format": "json"},
        timeout=TIMEOUT,
    )
    resp.raise_for_status()
    found = []
    for item in resp.json().get("results") or []:
        try:
            lat, lon = float(item["latitude"]), float(item["longitude"])
        except (KeyError, TypeError, ValueError):
            continue
        name = str(item.get("name") or "").strip()
        if not name:
            continue
        region = ", ".join(str(x) for x in (item.get("admin1"), item.get("country")) if x)
        found.append({"name": name[:40], "region": region[:60],
                      "lat": round(lat, 4), "lon": round(lon, 4)})
    return found


def fetch(loc: dict[str, Any]) -> dict[str, Any]:
    """One GET for current + hourly (next 24 h) + daily (7 days). Raises `requests` errors upward."""
    resp = requests.get(
        API,
        params={
            "latitude": loc["lat"],
            "longitude": loc["lon"],
            "current": "temperature_2m,apparent_temperature,relative_humidity_2m,"
                       "weather_code,wind_speed_10m",
            "hourly": "temperature_2m,precipitation_probability,weather_code",
            "daily": "weather_code,temperature_2m_max,temperature_2m_min,"
                     "precipitation_probability_max,sunrise,sunset",
            "timezone": "auto",
            "forecast_days": 7,
        },
        timeout=TIMEOUT,
    )
    resp.raise_for_status()
    data = resp.json()
    cur = data.get("current") or {}
    hourly = data.get("hourly") or {}
    daily = data.get("daily") or []
    now = str(cur.get("time") or "")
    hours: list[dict[str, Any]] = []
    times = hourly.get("time") or []
    start = next((i for i, t in enumerate(times) if str(t) >= now[:13] + ":00"), 0)
    for i in range(start, min(start + 24, len(times))):
        hours.append({
            "t": str(times[i]),
            "temp": hourly.get("temperature_2m", [None] * len(times))[i],
            "pop": hourly.get("precipitation_probability", [None] * len(times))[i],
            "code": hourly.get("weather_code", [None] * len(times))[i],
        })
    days = []
    d = data.get("daily") or {}
    for i, day in enumerate(d.get("time") or []):
        days.append({
            "date": str(day),
            "code": (d.get("weather_code") or [None])[i],
            "hi": (d.get("temperature_2m_max") or [None])[i],
            "lo": (d.get("temperature_2m_min") or [None])[i],
            "pop": (d.get("precipitation_probability_max") or [None])[i],
            "sunrise": (d.get("sunrise") or [None])[i],
            "sunset": (d.get("sunset") or [None])[i],
        })
    return {
        "location": loc,
        "now": {
            "time": now,
            "temp": cur.get("temperature_2m"),
            "apparent": cur.get("apparent_temperature"),
            "humidity": cur.get("relative_humidity_2m"),
            "wind": cur.get("wind_speed_10m"),
            "code": cur.get("weather_code"),
        },
        "hours": hours,
        "days": days,
    }
