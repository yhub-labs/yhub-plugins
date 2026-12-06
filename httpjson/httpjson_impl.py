"""httpjson implementation: config file, one JSON read, path resolution and template rendering.

Everything here is host-free on purpose (same split as ``weather_impl.py``): the adapter in
``plugin.py`` turns a :class:`CardError` into a translated message, this module only knows codes.

A card is one wall cell::

    {"id": "btc", "title": "BTC",
     "url": "https://api.coingecko.com/api/v3/simple/price?ids=bitcoin&vs_currencies=usd",
     "path": "bitcoin",
     "blocks": [{"label": "USD", "value": "{usd:,.0f}"}],
     "detail": ["24h {usd_24h_change:+.2f}%"]}

Templates are Python format strings over the **whole document**, with ``{.}`` meaning the node
``path`` selected: ``{current_condition.0.temp_C}`` and ``{.:.1f}`` both work, and a missing path
renders as an empty string (the panel lists the real fields, so a typo is visible rather than fatal).
"""

from __future__ import annotations

import json
import os
import pathlib
import re
from typing import Any
from urllib.parse import urlsplit

import requests

CONFIG_NAME = "httpjson.json"
TIMEOUT = 8
MAX_BYTES = 2 * 1024 * 1024
MAX_TITLE = 16
MAX_BLOCKS = 6
MAX_DETAIL = 5
MAX_HEADERS = 10
MAX_FIELDS = 200
DEFAULT_REFRESH = 300
MIN_REFRESH = 15
ZONES = ("status", "todo")
SPANS = ("sm", "md", "lg", "full")
TONES = ("ok", "warn", "alert")


class CardError(Exception):
    """A card that cannot be shown. ``code`` is a stable token; ``detail`` is user-visible context."""

    def __init__(self, code: str, detail: str = ""):
        super().__init__(detail or code)
        self.code = code
        self.detail = detail


# ---------------------------------------------------------------- config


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


def slug(text: str, fallback: str = "card") -> str:
    """A stable cell-id suffix: ASCII kept, anything else gets a short hash (so `汇率` and `金价`
    cannot both collapse to one id and silently overwrite each other)."""
    import hashlib

    raw = (text or "").strip()
    ascii_part = re.sub(r"[^a-z0-9._-]+", "-", raw.lower()).strip("-.")
    if ascii_part:
        return ascii_part
    digest = hashlib.sha1(raw.encode("utf-8")).hexdigest()[:6]
    return f"{fallback}-{digest}"


ENV_NAME = ".env"
ENV_KEY = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def env_path() -> pathlib.Path:
    """The host's secret store — the same file ``services``/``links`` read ``${NAME}`` from."""
    return config_dir() / ENV_NAME


def _env_lines() -> list[str]:
    try:
        return env_path().read_text(encoding="utf-8").splitlines()
    except OSError:
        return []


def _env_key(line: str) -> str:
    text = line.strip()
    if not text or text.startswith("#") or "=" not in text:
        return ""
    return text.partition("=")[0].strip()


def env_names() -> list[str]:
    """The variable **names** only. Values never leave this process — not to the panel, not to a log."""
    names: list[str] = []
    for line in _env_lines():
        key = _env_key(line)
        if key and key not in names:
            names.append(key)
    return names


def _write_env(lines: list[str]) -> None:
    """Rewrite the file atomically, keeping every other line (comments included) exactly as it was."""
    path = env_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        mode = path.stat().st_mode & 0o777
    except OSError:
        mode = 0o600
    tmp = path.parent / (ENV_NAME + ".tmp")
    tmp.write_text("\n".join(lines).rstrip("\n") + "\n", encoding="utf-8")
    os.chmod(tmp, mode or 0o600)
    os.replace(tmp, path)


def env_set(name: Any, value: Any) -> bool:
    """Set or replace one variable; returns ``True`` when it was new.

    A value is written, never echoed: the caller gets a name back, not the secret. ``ValueError``
    codes come back as :class:`CardError` so the panel can say what is wrong with the name or value.
    """
    key = _text(name)
    if not ENV_KEY.match(key):
        raise CardError("env_name", key)
    text = str(value if value is not None else "")
    if "\n" in text or "\r" in text or "\0" in text:
        raise CardError("env_value")
    text = text.strip().strip('"').strip("'").strip()
    if not text:
        raise CardError("env_value")
    lines = _env_lines()
    rendered = f"{key}={text}"
    for index, line in enumerate(lines):
        if _env_key(line) == key:
            lines[index] = rendered
            _write_env(lines)
            return False
    lines.append(rendered)
    _write_env(lines)
    return True


def env_unset(name: Any) -> bool:
    """Remove one variable's line (comments and other variables stay); ``False`` when it was absent."""
    key = _text(name)
    lines = _env_lines()
    kept = [line for line in lines if _env_key(line) != key]
    if len(kept) == len(lines):
        return False
    _write_env(kept)
    return True


def read_env() -> dict[str, str]:
    """``${NAME}`` values from the config root's ``.env`` — the host's own secret store.

    Values are only ever used to build one request: they are never logged, never returned, and an
    unresolved name stays literal so the panel shows ``${NAME}`` instead of a broken request.
    """
    out: dict[str, str] = {}
    for line in _env_lines():
        key = _env_key(line)
        if not key:
            continue
        value = line.strip().partition("=")[2].strip().strip('"').strip("'")
        out[key] = value
    return out


_ENV_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


def expand(value: str, env: dict[str, str] | None = None) -> str:
    """``${NAME}`` → process env, then the config root's ``.env``; unknown names stay literal."""
    table = read_env() if env is None else env

    def one(match: re.Match) -> str:
        name = match.group(1)
        return os.environ.get(name) or table.get(name) or match.group(0)

    return _ENV_RE.sub(one, str(value or ""))


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _text(value: Any, limit: int = 0) -> str:
    out = str(value if value is not None else "").strip()
    return out[:limit] if limit else out


def make_card(raw: dict[str, Any], *, index: int = 0) -> dict[str, Any]:
    """One validated card. Raises :class:`CardError` (``strict`` config save and the CLI both use it)."""
    url = _text(raw.get("url"))
    if not url:
        raise CardError("url")
    if urlsplit(expand(url)).scheme not in ("http", "https"):
        raise CardError("url", url)
    title = _text(raw.get("title"), MAX_TITLE)
    card_id = slug(_text(raw.get("id")) or title or url)
    if not title:
        title = card_id[:MAX_TITLE]

    blocks = []
    for item in raw.get("blocks") or []:
        if not isinstance(item, dict):
            continue
        value = _text(item.get("value"))
        if not value:
            continue
        block = {"label": _text(item.get("label")), "value": value}
        if item.get("tone") in TONES:
            block["tone"] = item["tone"]
        if item.get("valueOnly") is True:
            block["valueOnly"] = True
        blocks.append(block)
    blocks = blocks[:MAX_BLOCKS]

    detail = [_text(x) for x in (raw.get("detail") or []) if _text(x)][:MAX_DETAIL]
    value = _text(raw.get("value"))
    if not value and not blocks:
        raise CardError("empty")

    headers = {}
    for key, val in (raw.get("headers") or {}).items() if isinstance(raw.get("headers"), dict) else []:
        name = _text(key)
        if name:
            headers[name] = _text(val)
    headers = dict(list(headers.items())[:MAX_HEADERS])

    try:
        refresh = int(raw.get("refresh") or DEFAULT_REFRESH)
    except (TypeError, ValueError):
        refresh = DEFAULT_REFRESH
    refresh = max(MIN_REFRESH, min(refresh, 86400))
    try:
        stale_after = int(raw.get("stale_after") or max(refresh * 3, refresh + 60))
    except (TypeError, ValueError):
        stale_after = max(refresh * 3, refresh + 60)

    return {
        "id": card_id,
        "title": title,
        "url": url,
        "path": _text(raw.get("path")),
        "value": value,
        "blocks": blocks,
        "detail": detail,
        "headers": headers,
        "refresh": refresh,
        "stale_after": max(1, stale_after),
        "zone": raw.get("zone") if raw.get("zone") in ZONES else "status",
        "span": raw.get("span") if raw.get("span") in SPANS else "md",
        "order": max(0, raw["order"]) if _is_int(raw.get("order")) else index,
    }


def clean_cards(items: Any, *, strict: bool = True) -> tuple[list[dict[str, Any]], list[str]]:
    """Validated cards. ``strict`` raises on the first bad card (HTTP save); otherwise bad ones are
    skipped with a note (a config file edited by hand must not take the whole tool down)."""
    cards: list[dict[str, Any]] = []
    notes: list[str] = []
    seen: set[str] = set()
    for index, item in enumerate(items if isinstance(items, list) else []):
        if not isinstance(item, dict):
            if strict:
                raise CardError("config", f"cards[{index}]")
            notes.append(f"cards[{index}]: not an object")
            continue
        try:
            card = make_card(item, index=index)
        except CardError as exc:
            if strict:
                raise
            notes.append(f"cards[{index}]: {exc.code} {exc.detail}".strip())
            continue
        if card["id"] in seen:
            if strict:
                raise CardError("dup", card["id"])
            notes.append(f"cards[{index}]: duplicate id {card['id']}")
            continue
        seen.add(card["id"])
        cards.append(card)
    return cards, notes


def load() -> dict[str, Any]:
    path = config_path()
    if not path.exists():
        return {"cards": []}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"cards": []}
    cards, _ = clean_cards(raw.get("cards") if isinstance(raw, dict) else None, strict=False)
    return {"cards": cards}


def save(cfg: dict[str, Any]) -> dict[str, Any]:
    path = config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return cfg


# ---------------------------------------------------------------- read side

_INDEX = re.compile(r"\[(\d+)\]")


def split_path(path: str) -> list[str]:
    """``a.b[0].c`` / ``a.b.0.c`` / ``$.a`` → ``["a", "b", "0", "c"]`` (``""``/``$``/``.`` = the root)."""
    text = _text(path)
    if text in ("", "$", "."):
        return []
    text = text.removeprefix("$").lstrip(".")
    return [part for part in _INDEX.sub(r".\1", text).replace("[", ".").replace("]", "").split(".") if part]


def resolve(node: Any, path: str) -> Any:
    """Follow a path; ``None`` when it does not exist (a missing field is not an error)."""
    for part in split_path(path):
        if isinstance(node, dict):
            if part not in node:
                return None
            node = node[part]
        elif isinstance(node, list):
            try:
                node = node[int(part)]
            except (ValueError, IndexError):
                return None
        else:
            return None
    return node


def fields(node: Any, prefix: str = "", out: list[dict[str, str]] | None = None, depth: int = 0) -> list[dict[str, str]]:
    """Flat ``[{path, sample}]`` list for the panel's click-to-insert field browser (bounded)."""
    out = [] if out is None else out
    if len(out) >= MAX_FIELDS or depth > 6:
        return out
    if isinstance(node, dict):
        for key, value in node.items():
            child = f"{prefix}.{key}" if prefix else str(key)
            if isinstance(value, (dict, list)):
                fields(value, child, out, depth + 1)
            else:
                out.append({"path": child, "sample": _sample(value)})
                if len(out) >= MAX_FIELDS:
                    return out
    elif isinstance(node, list):
        for index, value in enumerate(node[:8]):
            # Template syntax, not the config syntax: `{a[0].b}` is what `str.format_map` can walk
            child = f"{prefix}[{index}]"
            if isinstance(value, (dict, list)):
                fields(value, child, out, depth + 1)
            else:
                out.append({"path": child, "sample": _sample(value)})
            if len(out) >= MAX_FIELDS:
                return out
    return out


def _sample(value: Any, limit: int = 40) -> str:
    text = _plain(value)
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _plain(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float):
        if value.is_integer() and abs(value) < 1e15:
            return str(int(value))
        if abs(value) >= 1e-6:
            return f"{value:.6f}".rstrip("0").rstrip(".")
        return f"{value:.2e}"
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return str(value)


def _number(value: Any) -> float | None:
    """A template spec on a numeric *string* still formats: wttr.in answers ``"21"``, not ``21``."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip().rstrip("%").replace(",", ""))
        except ValueError:
            return None
    return None


class _Missing:
    """An unknown path renders as nothing — inside a format spec, an attribute or an index too."""

    def __str__(self) -> str:
        return ""

    def __format__(self, spec: str) -> str:
        return ""

    def __getattr__(self, name: str) -> "_Missing":
        return self

    def __getitem__(self, key: object) -> "_Missing":
        return self


_MISSING = _Missing()
_DOT = re.compile(r"\{\.(:[^}]*)?\}")


def _show(value: Any, spec: str = "") -> str:
    if spec:
        number = _number(value)
        if number is not None:
            try:
                return format(number, spec)
            except (ValueError, TypeError):
                return _plain(value)
    return _plain(value)


class _Ref:
    """One node of the document, addressed by Python's own field syntax: ``{a.b[0].c:,.0f}``.

    ``str.format_map`` walks the path itself (``__getitem__`` for the first name, then attribute and
    index access), so navigation has to live in the value it is handed — this class is that value.
    Every miss records the path and renders as an empty string.
    """

    # Underscored slots on purpose: a document field called `value` or `missing` must be reachable as
    # `{a.value}`, so no attribute of this class may shadow one.
    __slots__ = ("_node", "_gaps")

    def __init__(self, node: Any, gaps: list[str]):
        self._node = node
        self._gaps = gaps

    def _gap(self, name: str) -> _Missing:
        self._gaps.append(name)
        return _MISSING

    def __getattr__(self, name: str) -> Any:
        node = self._node
        if isinstance(node, dict) and name in node:
            return _Ref(node[name], self._gaps)
        if isinstance(node, list) and name.isdigit():
            # `{a.0.b}` is not the documented form, but a hand-written one should not go blank
            try:
                return _Ref(node[int(name)], self._gaps)
            except IndexError:
                pass
        return self._gap(name)

    def __getitem__(self, key: Any) -> Any:
        node = self._node
        if isinstance(node, list):
            try:
                return _Ref(node[int(key)], self._gaps)
            except (TypeError, ValueError, IndexError):
                return self._gap(str(key))
        if isinstance(node, dict):
            if key in node:
                return _Ref(node[key], self._gaps)
            try:
                if str(key) in node:
                    return _Ref(node[str(key)], self._gaps)
            except TypeError:
                pass
        return self._gap(str(key))

    def __str__(self) -> str:
        return _plain(self._node)

    def __format__(self, spec: str) -> str:
        return _show(self._node, spec)


class _Ctx:
    """The mapping handed to ``format_map``: a bare name is looked up in the document, then in the focus."""

    def __init__(self, data: Any, focus: Any, missing: list[str]):
        self.data = data
        self.focus = focus
        self.missing = missing

    def __getitem__(self, key: str) -> Any:
        for node in (self.data, self.focus):
            if isinstance(node, dict) and key in node:
                return _Ref(node[key], self.missing)
            if isinstance(node, list) and key.isdigit():
                try:
                    return _Ref(node[int(key)], self.missing)
                except IndexError:
                    break
        self.missing.append(key)
        return _MISSING


def render(template: str, data: Any, focus: Any = None) -> tuple[str, list[str]]:
    """Render one template against the document; returns ``(text, missing_paths)``.

    ``{a.b[0].c}`` reads a field, ``{price:,.0f}`` formats it, ``{.}`` is the node ``path`` selected.
    """
    text = str(template or "")
    missing: list[str] = []

    def dot(match: re.Match) -> str:
        return _show(focus, (match.group(1) or "")[1:])

    if "{." in text:
        text = _DOT.sub(dot, text)
    try:
        return text.format_map(_Ctx(data, focus, missing)), missing
    except (ValueError, IndexError, KeyError, TypeError, AttributeError):
        raise CardError("template", template)


# ---------------------------------------------------------------- one card


def fetch(card: dict[str, Any]) -> Any:
    """GET the card's URL and parse JSON. Raises :class:`CardError` with a safe message."""
    env = read_env()
    url = expand(card["url"], env)
    if urlsplit(url).scheme not in ("http", "https"):
        raise CardError("url", card["url"])
    headers = {name: expand(value, env) for name, value in (card.get("headers") or {}).items()}
    headers.setdefault("Accept", "application/json")
    headers.setdefault("User-Agent", "Y-Hub httpjson")
    try:
        with requests.get(url, headers=headers, timeout=TIMEOUT, stream=True) as resp:
            resp.raise_for_status()
            raw = resp.raw.read(MAX_BYTES + 1, decode_content=True)
    except requests.RequestException as exc:
        # The exception text can carry the URL's query (a token): only the scheme/host/path is shown
        raise CardError("fetch", _display_url(url)) from exc
    if len(raw) > MAX_BYTES:
        raise CardError("large", f"{len(raw) // 1024} KiB")
    try:
        return json.loads(raw)
    except ValueError as exc:
        raise CardError("json", _display_url(url)) from exc


def _display_url(url: str) -> str:
    """Scheme + host + path: a query string can hold an API key, and messages end up in a cell."""
    parts = urlsplit(url)
    host = parts.hostname or ""
    if parts.port:
        host = f"{host}:{parts.port}"
    return f"{parts.scheme}://{host}{parts.path}"


def render_card(card: dict[str, Any], *, data: Any = None) -> dict[str, Any]:
    """Fetch (unless ``data`` is given) and render one card. Raises :class:`CardError`."""
    document = fetch(card) if data is None else data
    focus = document
    if card.get("path"):
        focus = resolve(document, card["path"])
        if focus is None:
            raise CardError("path", card["path"])
    missing: list[str] = []
    summary = ""
    if card.get("value"):
        summary, gaps = render(card["value"], document, focus)
        missing += gaps
    blocks = []
    for block in card.get("blocks") or []:
        label, gaps = render(block.get("label") or "", document, focus)
        value, gaps2 = render(block.get("value") or "", document, focus)
        missing += gaps + gaps2
        rendered = {"label": label, "value": value}
        if block.get("tone"):
            rendered["tone"] = block["tone"]
        if block.get("valueOnly"):
            rendered["valueOnly"] = True
        blocks.append(rendered)
    detail = []
    for template in card.get("detail") or []:
        text, gaps = render(template, document, focus)
        missing += gaps
        if text.strip():
            detail.append({"text": text.strip()})
    return {"summary": summary.strip(), "blocks": blocks, "detail": detail[:MAX_DETAIL],
            "missing": sorted(set(missing))}


def preview(card: dict[str, Any]) -> dict[str, Any]:
    """What the panel's live preview shows: the rendered card **and** the fields behind it."""
    document = fetch(card)
    rendered = render_card(card, data=document)
    focus = resolve(document, card["path"]) if card.get("path") else document
    return {
        "summary": rendered["summary"],
        "blocks": rendered["blocks"],
        "detail": rendered["detail"],
        "missing": rendered["missing"],
        "fields": fields(document),
        "focus": _plain(focus) if not isinstance(focus, (dict, list)) else _sample(focus, 120),
        "node": json.dumps(focus, ensure_ascii=False)[:4000] if isinstance(focus, (dict, list)) else None,
    }
