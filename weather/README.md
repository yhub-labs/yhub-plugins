# Weather, a Y-Hub plugin

Current conditions and a 7-day forecast for every location you configure — as **one wall card each**,
plus a CLI, an HTTP API and its own screen. Data comes from [open-meteo](https://open-meteo.com/):
free, no API key, so there is nothing to sign up for before it works.

```bash
yhub plugin install weather                                # by registry id (the default index)
yhub plugin install ~/Projects/yhub-labs/yhub-plugins/weather --id weather   # from a local checkout
yhub weather add 上海 31.23 121.47                          # one location, one wall card
yhub weather add 北京 39.90 116.40
yhub weather now 北京                                       # CLI
yhub weather forecast                                      # 7 days
```

Each location becomes a wall cell `weather.<slug>` on the next refresh, and the workbench shows the
panel at `/?tool=weather` (24-hour strip + 7 days).

## Four faces, one config

| Face | What it exposes |
| --- | --- |
| `TOOL_META["tiles"]` | **one wall cell per location** — a producer function read from `weather.json` on every discovery pass (see the host's `docs/plugins.md` §9) |
| `faces.cli` | `yhub weather now \| forecast \| list \| add \| remove` |
| `faces.routes` | `GET /api/weather?location=`, `GET\|POST /api/weather/config` |
| `presentation.panel` | `panel/index.html`, served at `/api/plugins/weather/panel` |

## Files

| File | What it is |
| --- | --- |
| `plugin.json` | the declaration: id, `@key` name/description, faces, `presentation.panel` |
| `plugin.py` | code hooks (`ready`, `status`, `tiles`) and the handlers those faces name |
| `weather_impl.py` | everything with no host knowledge: config file, open-meteo read, WMO code table |
| `locales/{en,zh-CN}.json` | this plugin's own strings, registered as `plugins.weather.*` |
| `panel/index.html` | one self-contained screen; no build step, no dependencies |

Config lives at `~/.yhub/weather.json` (`{"unit": "c", "locations": [{"id", "name", "lat", "lon"}]}`)
and follows `YHUB_CONFIG_DIR`, like the host.

`lat`/`lon` for any place: <https://open-meteo.com/en/docs> has a search box, or use the coordinates
from any map.
