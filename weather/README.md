# Weather, a Y-Hub plugin

Current conditions and a 7-day forecast for every location you add — as **one wall card each**, plus
a CLI, an HTTP API and its own screen. Data comes from [open-meteo](https://open-meteo.com/): free, no
API key, so there is nothing to sign up for before it works.

```bash
yhub plugin install weather                                # by registry id (the default index)
yhub plugin install ~/Projects/yhub-labs/yhub-plugins/weather --id weather   # from a local checkout
yhub weather add 上海                                       # name only: the place is looked up
yhub weather add 北京 39.90 116.40                          # or pin the coordinates yourself
yhub weather search 柏林                                    # what the lookup would return
yhub weather now 北京                                       # CLI
yhub weather forecast                                      # 7 days
yhub weather list && yhub weather remove 上海
```

The wall card **draws itself**: a hero (icon, temperature, condition), one facts line and the next 24
hours as a small curve, all in a sandboxed iframe that gets its numbers over `postMessage` — no network,
no host API (see the host's `docs/plugin-trust.md`). The panel is where the detail lives.

The same three moves live in the panel at `/?tool=weather`: **添加位置** searches open-meteo's free
gazetteer, one click adds the result, the ✕ on a place removes it, and the `°C`/`°F` switch saves the
unit. Each location becomes a wall cell `weather.<slug>` on the next refresh.

## Four faces, one config

| Face | What it exposes |
| --- | --- |
| `TOOL_META["tiles"]` | **one wall cell per location** — a producer function read from `weather.json` on every discovery pass (see the host's `docs/plugins.md` §9) |
| `faces.cli` | `yhub weather now \| forecast \| search \| list \| add \| remove` |
| `faces.routes` | `GET /api/weather?location=`, `GET\|POST /api/weather/config`, `GET /api/weather/search?q=`, `POST\|DELETE /api/weather/locations` |
| `presentation.panel` | `panel/index.html`, served at `/api/plugins/weather/panel` |

Adding a place is one route, not a client-side convention: `POST /api/weather/locations` takes
`{name, lat, lon}` and falls back to the name lookup when the coordinates are missing, so the panel,
`curl` and the CLI write exactly the same `weather.json` and get exactly the same wall cell.
`GET /api/weather/search?q=` answers `{results: [{name, region, lat, lon}]}` in the UI language (an
empty list for "no such place" is a normal answer, not an error).

## Files

| File | What it is |
| --- | --- |
| `plugin.json` | the declaration: id, `@key` name/description, faces, `presentation.panel` |
| `plugin.py` | code hooks (`ready`, `status`, `tiles`) and the handlers those faces name |
| `weather_impl.py` | everything with no host knowledge: config file, open-meteo read + place search, WMO code table |
| `locales/{en,zh-CN}.json` | this plugin's own strings, registered as `plugins.weather.*` |
| `panel/index.html` | one self-contained screen; no build step, no dependencies |

Config lives at `~/.yhub/weather.json` (`{"unit": "c", "locations": [{"id", "name", "lat", "lon"}]}`)
and follows `YHUB_CONFIG_DIR`, like the host. The id is derived from the name (`上海` → `x-<hash>`,
`Tokyo` → `tokyo`), so adding the same name twice updates that place instead of duplicating it.

Coordinates by hand are still fine: <https://open-meteo.com/en/docs> has a search box, or use any map.
Neither open-meteo endpoint needs a key; both are only reached from the backend, never from the page.
