# JSON Cards, a Y-Hub plugin

Any JSON endpoint as a **wall card** — URL, a JSON path, and templates. No code, no per-API plugin:
the card builder in the panel shows the endpoint's real fields, you click one, it lands in a template.

```bash
yhub plugin install httpjson
yhub httpjson preview "https://api.binance.com/api/v3/ticker/24hr?symbol=BTCUSDT"   # what fields exist
yhub httpjson add BTC "https://api.binance.com/api/v3/ticker/24hr?symbol=BTCUSDT" \
    --value '{lastPrice:,.0f} USD ({priceChangePercent:+.2f}%)'
yhub httpjson test btc
yhub httpjson env                                            # variable names a card can use
yhub httpjson list && yhub httpjson remove btc
```

The panel at `/?tool=httpjson` is the same thing with a live preview: **presets** (Bitcoin, weather,
USD rates), a card list, the editor, and the field browser on the right.

## A card

```json
{
  "id": "btc", "title": "BTC", "span": "md", "refresh": 120,
  "url": "https://api.binance.com/api/v3/ticker/24hr?symbol=BTCUSDT",
  "path": "",
  "value": "",
  "blocks": [
    { "label": "USD", "value": "{lastPrice:,.0f}" },
    { "label": "24h", "value": "{priceChangePercent:+.2f}%", "tone": "ok" },
    { "label": "Vol", "value": "{quoteVolume:,.0f}" }
  ],
  "detail": ["High {highPrice:,.0f} · Low {lowPrice:,.0f}"]
}
```

| Key | Meaning |
| --- | --- |
| `title` | what the card is called (≤16 chars); `id` is derived from it and stays stable |
| `url` | a `GET` that answers JSON. `${NAME}` is read from the config root's `.env` — a token never goes in this file |
| `path` | the node the templates focus on, e.g. `current_condition[0]`; empty = the whole document |
| `value` | the main line (a text card) |
| `blocks` | 1–6 `{label, value, tone?}` metrics; **with blocks the card renders as the compact metric card** |
| `detail` | up to 5 note lines |
| `headers` | extra request headers, e.g. `{"Authorization": "Bearer ${API_TOKEN}"}` |
| `span` / `zone` / `refresh` / `stale_after` | wall placement and polling |

Templates are Python format strings over the **whole document**: `{a.b[0].c}` reads a field,
`{price:,.0f}` formats it (`{price:+.2f}%`, `{n:,}` …), `{.}` is the node `path` selected, and a
missing field renders as nothing (the panel lists it, so a typo is visible, not fatal). Numbers that
arrive as strings (`"44364.64"`) are still formatted as numbers.

## Secrets: headers and `.env`

A card that needs a token keeps the token **out of the card**: write it to the config root's `.env`
once and reference it as `${NAME}` in the URL or a header. The panel has a Variables panel for exactly
that — add a name and a value, then click the name to insert `${NAME}` into whichever field you were
editing; a card that references a name `.env` does not define says so before the fetch fails.

Values are **written, never read back**: `GET /api/httpjson/env` answers names only, a value never
appears in a response, a log line or a cell, and `detail`/error text always drops the query string
(a `?token=` in a URL never ends up on screen). The file is the host's own secret store — the same one
`services` and `links` expand `${NAME}` from — so anything already in it is listed and reusable.

```bash
yhub httpjson env            # names only, never values
```

Editing keeps every other line of `.env` intact (comments included), writes atomically and preserves
the file's permissions. A new file is created `0600`.

## Two worked examples

Weather — one card per city, by name (wttr.in needs no key):

```json
{
  "title": "上海天气", "url": "https://wttr.in/Shanghai?format=j1",
  "path": "current_condition[0]", "refresh": 600,
  "blocks": [
    { "label": "气温", "value": "{temp_C}°C" },
    { "label": "体感", "value": "{FeelsLikeC}°C" },
    { "label": "湿度", "value": "{humidity}%" }
  ],
  "detail": [
    "{weatherDesc[0].value} · {windspeedKmph} km/h",
    "今天 {weather[0].mintempC}°C ~ {weather[0].maxtempC}°C"
  ]
}
```

`weatherDesc[0].value` is English; wttr also ships `lang_zh[0].value`, `lang_ja[0].value` and friends —
swap the field for a Chinese card. Copy the card and change the city for a second one.

Bitcoin — price, 24 h change and volume in one call:

```json
{
  "title": "BTC", "url": "https://api.binance.com/api/v3/ticker/24hr?symbol=BTCUSDT",
  "refresh": 120,
  "blocks": [
    { "label": "USD", "value": "{lastPrice:,.0f}" },
    { "label": "24h", "value": "{priceChangePercent:+.2f}%", "tone": "ok" },
    { "label": "Vol", "value": "{quoteVolume:,.0f}" }
  ],
  "detail": ["High {highPrice:,.0f} · Low {lowPrice:,.0f}"]
}
```

Binance is blocked on some networks; `https://api.coinbase.com/v2/prices/BTC-USD/spot` (`data.amount`),
`https://www.okx.com/api/v5/market/ticker?instId=BTC-USDT` (`data[0].last`) and
`https://api.coingecko.com/api/v3/simple/price?ids=bitcoin&vs_currencies=usd` (`bitcoin.usd`) all work
the same way — the third one rate-limits unauthenticated traffic, so it is a poor wall card.

## Three faces, one config

| Face | What it exposes |
| --- | --- |
| `TOOL_META["tiles"]` | **one wall cell per card**, produced from `httpjson.json` on every discovery pass |
| `faces.cli` | `yhub httpjson list \| env \| add \| test \| preview \| remove` |
| `faces.routes` | `GET\|POST /api/httpjson/config`, `POST /api/httpjson/preview`, `GET\|POST\|DELETE /api/httpjson/env` |
| `presentation.panel` | `panel/index.html` at `/api/plugins/httpjson/panel` |

`POST /api/httpjson/preview` is what makes the builder cheap: it fetches the unsaved card and answers
both the rendered result and the flattened field list (`[{path, sample}]`) the chips are made of.

A broken card never takes the wall down: a failed fetch, a non-JSON answer, a bad path or a bad
template is that cell's `source_error` with a message and a hint, and the other cards keep refreshing.
`detail` never carries a query string (it can hold a token), and only 2 MiB of JSON is read.

## Files

| File | What it is |
| --- | --- |
| `plugin.json` | the declaration: id, `@key` name/description, faces, `presentation.panel` |
| `plugin.py` | code hooks (`ready`, `status`, `tiles`), the routes and the CLI handlers |
| `httpjson_impl.py` | host-free: config file, HTTP read, JSON paths, template rendering |
| `locales/{en,zh-CN}.json` | this plugin's own strings, registered as `plugins.httpjson.*` |
| `panel/index.html` | one self-contained screen; no build step, no dependencies |

Cards live at `~/.yhub/httpjson.json` and follow `YHUB_CONFIG_DIR`, like the host.
