"""httpjson adapter (third-party plugin): any JSON API → one wall card per configured card.

The point of the plugin is that a new card needs no new code:

* ``faces.routes`` — ``/api/httpjson/config`` (read/save) and ``/api/httpjson/preview`` (the panel's
  live preview: fetch + render without saving)
* ``faces.cli``    — ``yhub httpjson list | add | test | preview | remove``
* ``presentation.tiles`` via ``TOOL_META["tiles"]`` — **one cell per card**, produced from
  ``httpjson.json`` at discovery time

A card is a URL, a JSON path and three templates (``value`` / ``blocks`` / ``detail``); see
``httpjson_impl.py`` for the syntax and ``README.md`` for the two worked examples (weather, Bitcoin).
"""

from __future__ import annotations

import importlib.util
import json
import pathlib
import sys

from fastapi import Request

from yhub.plugin_api import ToolError, clip, err, ok, translator

_HERE = pathlib.Path(__file__).resolve().parent


def _load_impl(name: str):
    """Execute ``<name>.py`` from this plugin directory — always the file that is on disk now.

    A plain ``import`` would hand back whatever module is already in ``sys.modules``. The host
    re-executes ``plugin.py`` when the plugin is reinstalled or updated while it runs, so a plain
    import would pair new handlers with the helper module the process loaded at startup. Loading by
    path under this plugin's own module name keeps both halves from the same install.
    """
    spec = importlib.util.spec_from_file_location(f"yhub_plugin_{name}", _HERE / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


W = _load_impl("httpjson_impl")

t = translator("httpjson")


def _field(payload: object, key: str):
    """One field of a route body: FastAPI hands over a model, a direct call hands over a dict."""
    if isinstance(payload, dict):
        return payload.get(key)
    return getattr(payload, key, None)


def _explain(exc: W.CardError) -> tuple[str, str]:
    """A CardError code → the two lines a cell (or the panel) shows. Codes are stable, text is not."""
    if exc.code == "path":
        return t("err.path", path=exc.detail), t("err.path_hint")
    if exc.code == "template":
        return t("err.template", template=clip(exc.detail, 40)), t("err.template_hint")
    if exc.code == "json":
        return t("err.json", url=exc.detail), t("err.json_hint")
    if exc.code == "large":
        return t("err.large", size=exc.detail), t("err.large_hint")
    if exc.code == "empty":
        return t("err.empty"), t("err.empty_hint")
    if exc.code == "env_name":
        return t("err.env_name", name=clip(exc.detail, 40)), t("err.env_name_hint")
    if exc.code == "env_value":
        return t("err.env_value"), t("err.env_value_hint")
    if exc.code == "dup":
        return t("err.dup", id=exc.detail), t("err.dup_hint")
    if exc.code == "url":
        return t("err.url", url=clip(exc.detail, 60)), t("err.url_hint")
    return t("err.fetch", url=clip(exc.detail, 60)), t("err.fetch_hint")


def _fail(exc: W.CardError) -> ToolError:
    """A CardError as the ToolError the three faces render (message + hint)."""
    message, hint = _explain(exc)
    return ToolError(message, hint=hint)


# ---------------------------------------------------------------- declarations


def _status() -> str:
    cards = W.load()["cards"]
    if not cards:
        return t("status.none")
    return t("status.ready", count=len(cards))


def _tiles() -> list[dict]:
    """One cell per card: the producer the host calls on every discovery pass."""
    tiles = []
    for card in W.load()["cards"]:
        tiles.append({
            "id": f"httpjson.{card['id']}",
            "zone": card["zone"],
            "order": 80 + card["order"],
            "title": card["title"],          # the card's own name: user data, never translated
            "source": f"httpjson:{card['id']}",
            "stale_after": card["stale_after"],
            "refresh": card["refresh"],
            "href": "/?tool=httpjson",
            "group": "httpjson",
            "critical": False,
            "enabled": True,
            "params": {"card": card["id"]},
            "fetch": _fetch_tiles,
            "span": card["span"],
            "page": 1,
        })
    return tiles


TOOL_META = {"ready": lambda: True, "status": _status, "tiles": _tiles}


# ---------------------------------------------------------------- cells


def _fetch_tiles(specs: list[dict]) -> dict:
    """`{cell_id: outcome}` for the whole batch; one broken card is that card's problem."""
    by_id = {card["id"]: card for card in W.load()["cards"]}
    out: dict[str, dict] = {}
    for spec in specs:
        card_id = str((spec.get("params") or {}).get("card") or "")
        card = by_id.get(card_id)
        if card is None:
            out[spec["id"]] = err(t("err.card_gone", id=card_id), t("err.card_gone_hint"))
            continue
        try:
            rendered = W.render_card(card)
        except W.CardError as exc:
            out[spec["id"]] = err(*_explain(exc))
            continue
        except Exception:  # noqa: BLE001 — an unexpected failure is this cell's status, not an exception
            out[spec["id"]] = err(t("err.fetch", url=clip(card["url"], 60)), t("err.fetch_hint"))
            continue
        # The host requires a non-empty summary even on a compact card (it is the tooltip/search
        # text), so a block-only card falls back to its own metrics instead of showing nothing.
        summary = rendered["summary"] or " · ".join(
            f"{b['label']} {b['value']}".strip() for b in rendered["blocks"]
        ) or card["title"]
        outcome = {"detail": rendered["detail"], "updated_at": None}
        if rendered["blocks"]:
            # `blocks` present = the host's compact metric card (the summary is not drawn there)
            outcome["blocks"] = rendered["blocks"]
        out[spec["id"]] = ok(clip(summary, 80), **outcome)
    return out


# ---------------------------------------------------------------- routes


def _config_get() -> dict:
    return {"ok": True, "config": W.load(), "path": str(W.config_path())}


def _config_save(payload: dict | None = None) -> dict:
    """Accept `{cards: [...]}`; every card is validated here so a bad one never reaches the wall."""
    raw = payload.get("cards") if isinstance(payload, dict) else getattr(payload, "cards", None)
    if not isinstance(raw, list):
        raise ToolError(t("err.config"), hint=t("err.config_hint"))
    try:
        cards, _ = W.clean_cards(raw, strict=True)
    except W.CardError as exc:
        raise _fail(exc)
    saved = W.save({"cards": cards})
    return {"ok": True, "config": saved, "path": str(W.config_path())}


async def _preview(request: Request):
    """Fetch and render one unsaved card — the panel's preview and field browser.

    Declared without ``params`` on purpose: the body is a whole card (nested objects), which the
    shared parameter schema cannot express, and nothing outside the panel needs this route.
    """
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001 — an unparseable body is a bad request, not a crash
        raise ToolError(t("err.config"), hint=t("err.config_hint"))
    raw = body.get("card") if isinstance(body, dict) else None
    if not isinstance(raw, dict):
        raise ToolError(t("err.config"), hint=t("err.config_hint"))
    try:
        card = W.make_card(raw)
    except W.CardError as exc:
        raise _fail(exc)
    try:
        return {"ok": True, **W.preview(card)}
    except W.CardError as exc:
        raise _fail(exc)
    except Exception:  # noqa: BLE001
        raise ToolError(t("err.fetch", url=clip(str(raw.get("url") or ""), 60)),
                        hint=t("err.fetch_hint"))


def _env_get() -> dict:
    """The variable names, never the values: the panel only needs to know what exists."""
    return {"ok": True, "path": str(W.env_path()), "vars": W.env_names()}


def _env_set(payload: dict | None = None) -> dict:
    name = _field(payload, "name")
    value = _field(payload, "value")
    try:
        created = W.env_set(name, value)
    except W.CardError as exc:
        raise _fail(exc)
    return {"ok": True, "name": str(name or "").strip(), "created": created,
            "vars": W.env_names(), "path": str(W.env_path())}


def _env_unset(name: str) -> dict:
    try:
        removed = W.env_unset(name)
    except W.CardError as exc:
        raise _fail(exc)
    if not removed:
        raise ToolError(t("err.env_missing", name=str(name or "").strip()),
                        hint=t("err.env_missing_hint"))
    return {"ok": True, "removed": str(name or "").strip(), "vars": W.env_names(),
            "path": str(W.env_path())}


# ---------------------------------------------------------------- CLI


def _cli_env(json_out: bool = False) -> int:
    """List the variable **names** (never values): what a card's `${NAME}` can resolve to."""
    names = W.env_names()
    if json_out:
        print(json.dumps({"ok": True, "path": str(W.env_path()), "vars": names},
                         ensure_ascii=False, indent=2))
        return 0
    if not names:
        print(t("cli.env_none", path=str(W.env_path())))
        return 0
    print(t("cli.env_head", path=str(W.env_path()), count=len(names)))
    for name in names:
        print(t("cli.env_line", name=name))
    return 0


def _cli_list() -> int:
    cards = W.load()["cards"]
    if not cards:
        print(t("status.none"))
        return 0
    for card in cards:
        print(t("cli.list_line", id=card["id"].ljust(16), title=card["title"].ljust(10),
                url=clip(card["url"], 60)))
    return 0


def _cli_add(title: str = "", url: str = "", path: str = "", value: str = "", json_out: bool = False) -> int:
    title, url = str(title or "").strip(), str(url or "").strip()
    if not title or not url:
        raise ToolError(t("cli.add_usage"))
    raw = {"title": title, "url": url}
    if path:
        raw["path"] = path
    if value:
        raw["value"] = value
    try:
        card = W.make_card(raw)
    except W.CardError as exc:
        raise _fail(exc)
    cfg = W.load()
    cards = [x for x in cfg["cards"] if x["id"] != card["id"]] + [card]
    W.save({"cards": cards})
    if json_out:
        print(json.dumps({"ok": True, "card": card}, ensure_ascii=False, indent=2))
        return 0
    print(t("cli.added", title=card["title"], id=card["id"]))
    return 0


def _cli_remove(card: str = "") -> int:
    card_id = str(card or "").strip()
    cfg = W.load()
    kept = [x for x in cfg["cards"] if card_id not in (x["id"], x["title"])]
    if len(kept) == len(cfg["cards"]):
        raise ToolError(t("err.card_gone", id=card_id), hint=t("err.card_gone_hint"))
    W.save({"cards": kept})
    print(t("cli.removed", id=card_id))
    return 0


def _find(card: str) -> dict:
    key = str(card or "").strip()
    for item in W.load()["cards"]:
        if key in (item["id"], item["title"]):
            return item
    raise ToolError(t("err.card_gone", id=key), hint=t("err.card_gone_hint"))


def _cli_test(card: str = "", json_out: bool = False) -> int:
    item = _find(card)
    try:
        rendered = W.render_card(item)
    except W.CardError as exc:
        raise _fail(exc)
    if json_out:
        print(json.dumps({"ok": True, "card": item["id"], **rendered}, ensure_ascii=False, indent=2))
        return 0
    if rendered["summary"]:
        print(rendered["summary"])
    for block in rendered["blocks"]:
        print(t("cli.block_line", label=block["label"], value=block["value"]))
    for note in rendered["detail"]:
        print(t("cli.detail_line", text=note["text"]))
    if rendered["missing"]:
        print(t("cli.missing", fields=", ".join(rendered["missing"])))
    return 0


def _cli_preview(url: str = "", path: str = "", json_out: bool = False) -> int:
    url = str(url or "").strip()
    if not url:
        raise ToolError(t("cli.preview_usage"))
    try:
        card = W.make_card({"url": url, "title": "preview", "path": path, "value": "{.}"})
    except W.CardError as exc:
        raise _fail(exc)
    try:
        data = W.fetch(card)
    except W.CardError as exc:
        raise _fail(exc)
    node = W.resolve(data, path) if path else data
    if path and node is None:
        raise ToolError(t("err.path", path=path), hint=t("err.path_hint"))
    found = W.fields(node if path else data)
    if json_out:
        print(json.dumps({"ok": True, "path": path, "fields": found}, ensure_ascii=False, indent=2))
        return 0
    print(t("cli.preview_head", path=path or "$", count=len(found)))
    for item in found[:40]:
        print(t("cli.field_line", path=item["path"], sample=item["sample"]))
    if len(found) > 40:
        print(t("cli.preview_more", count=len(found) - 40))
    return 0
