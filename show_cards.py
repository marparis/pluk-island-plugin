"""pluk_show: the agent draws a board of cards in the chat (charts, tables, checklists, steps, comparisons, key
figures...), only when it decides to; nothing runs on a schedule. docs/CARTES_PLUK_SHOW.md is the format our apps read.

The cards are Conduit's (pulse/card_schema.py and cards/card-schema.json, taken from hermes-conduit-notifier, MIT,
(c) 2026 Hermes Conduit contributors, see LICENSE-CONDUIT; its conduit_show is the model for this tool), limited to the
kinds PLUK draws (KINDS), without pictures or live names, and without a button that sends, taps, opens or copies: a
board shows. Card schema 9 (Conduit 0.336-0.350): charts draw twelve kinds (line, bar, area, pie and stacked, donut,
scatter, range, waterfall, histogram, combo, heatmap), and a composed card is built of sections that can hold charts,
tables, metrics, fields and run buttons. A composed card with ``state`` and ``code`` is interactive: the app runs its
code in a sandbox (pulse/cards/card-runtime.js, see docs/CARTES_PLUK_SHOW.md for its limits), keeps its values on the
host (card_state.py, which takes only the values the card declared) and the bot hears what the user changed at the
chat's next turn (``pre_llm_call``). A card can be exported as text and CSV (card_export.py); the apps draw the picture.

How a board reaches the user (lot 5 of docs/PLAN_VEILLE_2026-12-19.md):
- the tool checks the cards with card_schema and gives the model the exact errors to fix; nothing is shown then;
- a board that passes comes back in the tool's answer (``board``): Hermes keeps it in the chat's history as the tool's
  result, and sends it live in its ``tool.complete`` event, which is where our apps read it;
- at the end of the turn (``transform_llm_output``) the plugin adds the board to the reply as Markdown text, so Telegram,
  the CLI, the Hermes dashboard and older apps read it. For the Dashboard gateway (our apps) the text sits between two
  Markdown link definitions naming the board (``[pluk-board]: #pb-...`` ... ``[pluk-board-end]: #pb-...``): a Markdown
  reader shows nothing for them, and our apps put the drawn board in place of the text between them. Elsewhere the text
  comes alone. A Hermes without that hook: the tool hands the text to the model to put in its reply.
"""

from __future__ import annotations

import json
import logging
import re
import secrets
import threading
import time
from typing import Any, Optional

logger = logging.getLogger(__name__)

TOOL = "pluk_show"
FORMAT = 1
# The kinds our apps draw (Cockpit now, the phone next): the rest of Conduit's (maps, places, weather, media, contacts,
# statuses, diffs, reviews, composed cards with buttons) are refused with a word on what to use instead.
KINDS = ("stats", "chart", "table", "checklist", "steps", "comparison", "list", "timeline", "progress", "callout",
         "composed")
# A composed card's elements PLUK draws, and its one kind of button: run, which runs the card's own code in the app and
# sends nothing. Pictures, send, tap, open and copy buttons are left out.
ELEMENT_KINDS = frozenset(("text", "metric", "badge", "progress", "divider", "field", "button", "chart", "table"))
BUTTON_ACTIONS = frozenset(("run",))
MAX_CARDS = 6
MAX_NEXT = 3
TITLE_MAX = 80
BOARD_ID = re.compile(r"^pb-[0-9a-f]{16}$")
START = "[pluk-board]: #{id}"
END = "[pluk-board-end]: #{id}"
# The platforms whose replies our apps read (the Dashboard gateway names its sessions tui or desktop): the board's text
# goes between the two marks there, alone everywhere else (Telegram, the CLI...).
MARKED_PLATFORMS = frozenset(("", "tui", "desktop", "gui", "dashboard", "web", "webui", "api_server"))
PENDING_S = 3600.0
# Dropped quietly: a board only shows (no buttons or fields), loads no picture, and never replaces an earlier card.
_DROPPED_KEYS = ("live", "frames")

DESCRIPTION = (
    "Draw a board of cards under your reply in PLUK's apps (text elsewhere). Only when the user asks to see something "
    "this way, or when data reads clearly better drawn. Never for a plain answer, never on a schedule. Then add a "
    "sentence or two; don't repeat the board. Card {type,title?,<type's field>}: stats "
    "[{label,value,change?}]; chart {kind:line|bar|area|pie|stacked|donut|scatter|range|waterfall|"
    "histogram|combo|heatmap,labels,series:[{name?,values}],unit?}; table {columns,rows}; checklist [{text}]; steps "
    "[{text}]; comparison: options [{name,pros?,cons?}]; list [{title,detail?}]; timeline "
    "[{label,stops:[{time?,text}]}]; progress [{label,value,goal}]; callout {text,tone?}; composed: sections "
    "[{items:[{kind:text|metric|field|button|chart|table..}]}] +state [{name,number|text|on..}] +code (JS derive(state)): "
    "interactive; changes reach you next turn. Errors come back exact: fix, call again."
)

SCHEMA: dict[str, Any] = {
    "name": TOOL,
    "description": DESCRIPTION,
    "parameters": {
        "type": "object",
        "properties": {
            "title": {"type": "string", "maxLength": TITLE_MAX},
            "cards": {
                "type": "array", "minItems": 1, "maxItems": MAX_CARDS,
                "items": {
                    "type": "object",
                    "properties": {
                        "type": {"type": "string", "enum": list(KINDS)},
                        "title": {"type": "string"},
                        "source": {"type": "object", "properties": {"name": {"type": "string"}, "url": {"type": "string"}}},
                    },
                    "required": ["type"],
                },
            },
            "layout": {"type": "string", "enum": ["stack", "tabs"], "description": "tabs: one card at a time"},
            "next": {
                "type": "array", "maxItems": MAX_NEXT,
                "description": "Likely next messages, as the user would write them; a tap sends one.",
                "items": {"type": "string", "maxLength": 200},
            },
        },
        "required": ["cards"],
    },
}

_lock = threading.Lock()
# session id -> [(made at, board)], waiting for the turn's reply (transform_llm_output)
_pending: dict[str, list[tuple[float, dict[str, Any]]]] = {}
# False when this Hermes has no transform_llm_output hook: the tool then gives the model the text to write itself
_appends = True


def _schema() -> Any:
    from .pulse import card_schema

    return card_schema


def _prepared(raw: Any, index: int, notes: list[str]) -> Any:
    """One card as card_schema reads it: only PLUK's kinds, without what a board never holds, a stat's number as text."""
    if not isinstance(raw, dict):
        return raw
    kind = raw.get("type")
    if isinstance(kind, str) and kind.strip().lower() not in KINDS:
        notes.append(f"cards[{index}].type: \"{kind[:40]}\" isn't drawn here; use one of {', '.join(KINDS)}")
        return None
    card = {key: value for key, value in raw.items() if key not in _DROPPED_KEYS}
    if isinstance(card.get("actions"), list):
        card["actions"] = [item for item in card["actions"] if _run_button(item)]
        if not card["actions"]:
            del card["actions"]
    if isinstance(card.get("sections"), list):
        card["sections"] = [_section(section) for section in card["sections"]]
    if isinstance(card.get("list"), list):
        card["list"] = [{k: v for k, v in item.items() if k != "photo"} if isinstance(item, dict) else item
                        for item in card["list"]]
    if isinstance(card.get("stats"), list):
        card["stats"] = [{k: (_figure(v) if k in ("value", "change", "detail") else v) for k, v in item.items()}
                         if isinstance(item, dict) else item for item in card["stats"]]
    return card


def _run_button(item: Any) -> bool:
    return isinstance(item, dict) and str(item.get("action") or "").strip().lower() in BUTTON_ACTIONS


def _section(section: Any) -> Any:
    """A composed card's section with only the elements PLUK draws (a button only when it runs the card's code)."""
    if not isinstance(section, dict) or not isinstance(section.get("items"), list):
        return section
    items = [item for item in section["items"] if isinstance(item, dict)
             and str(item.get("kind") or "").strip().lower() in ELEMENT_KINDS
             and (str(item.get("kind")).strip().lower() != "button" or _run_button(item))]
    return {**section, "items": items}


def _figure(value: Any) -> Any:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return value
    return f"{value:g}" if isinstance(value, float) else str(value)


def check(args: Any) -> tuple[Optional[dict[str, Any]], list[str]]:
    """The board the arguments make, and the notes on what was cut or dropped; no board when a card was dropped or
    nothing is left, so the model fixes the cards rather than leave the user a board with holes."""
    cs = _schema()
    notes: list[str] = []
    if not isinstance(args, dict):
        return None, ["the arguments must be an object with cards"]
    raw_cards = args.get("cards")
    if not isinstance(raw_cards, list) or not raw_cards:
        return None, ["cards: a list of one to six cards is needed"]
    if len(raw_cards) > MAX_CARDS:
        notes.append(f"cards: at most {MAX_CARDS}; split the rest into another board")
        return None, notes
    cards: list[dict[str, Any]] = []
    refused = False
    for index, raw in enumerate(raw_cards):
        prepared = _prepared(raw, index, notes)
        card = cs.normalize_card(prepared, notes, f"cards[{index}]") if prepared is not None else None
        if card is None:
            refused = True
            continue
        cards.append(card)
    title = args.get("title")
    board: dict[str, Any] = {"v": FORMAT, "id": "pb-" + secrets.token_hex(8)}
    if isinstance(title, str) and cs.clean_text(title).strip():
        clean = " ".join(cs.clean_text(title).split())
        if len(clean) > TITLE_MAX:
            notes.append(f"title: cut to {TITLE_MAX} characters")
            clean = clean[:TITLE_MAX].rstrip()
        board["title"] = clean
    elif title is not None and not isinstance(title, str):
        notes.append("title: not text, left out")
    layout = cs.normalize_layout(args.get("layout"), notes)
    if layout:
        board["layout"] = layout
    follow = cs.normalize_next(args.get("next"), notes)
    if len(follow) > MAX_NEXT:
        notes.append(f"next: at most {MAX_NEXT}, the rest were left out")
        follow = follow[:MAX_NEXT]
    if follow:
        board["next"] = follow
    if refused or not cards:
        return None, notes
    board["cards"] = cards
    return board, notes


def markdown(board: dict[str, Any]) -> str:
    """The board as Markdown: what a client that doesn't draw it shows. Follow-ups are taps, so they stay out."""
    body = _schema().fallback_markdown(board.get("cards") or [])
    title = board.get("title")
    if title:
        body = f"**{_schema()._escape(title)}**\n\n{body}" if body else f"**{_schema()._escape(title)}**"
    return body


def marked(board: dict[str, Any]) -> str:
    """The board's text between its two marks, as our apps find it in a reply."""
    ident = board["id"]
    return f"{START.format(id=ident)}\n\n{markdown(board)}\n\n{END.format(id=ident)}"


def handler(args: Any = None, session_id: Any = None, **_: Any) -> str:
    try:
        board, notes = check(args)
    except Exception:  # noqa: BLE001 - a tool must never raise
        logger.warning("pluk_notify: pluk_show failed", exc_info=True)
        return json.dumps({"ok": False, "error": "unavailable",
                           "note": "The board could not be made. Say it in your reply instead."})
    if board is None:
        return json.dumps({"ok": False, "error": "invalid", "errors": notes[:40],
                           "note": "Nothing was shown. Fix these and call pluk_show again with the whole board."},
                          ensure_ascii=False)
    answer: dict[str, Any] = {"ok": True, "board": board}
    if notes:
        answer["notes"] = notes[:40]
    _declare(session_id, board)
    if _appends:
        _remember(session_id, board)
        answer["note"] = ("Shown. It is drawn under your reply in PLUK's apps and added as text elsewhere: end your "
                          "turn with a sentence or two about it, without repeating its content.")
    else:
        answer["markdown"] = markdown(board)
        answer["note"] = ("Shown in PLUK's apps. Other places don't draw it: end your reply with the markdown above "
                          "as it is.")
    return json.dumps(answer, ensure_ascii=False)


def _home() -> Any:
    from hermes_constants import get_hermes_home

    return get_hermes_home()


def _declare(session_id: Any, board: dict[str, Any]) -> None:
    """Writes down the board's interactive cards for the chat, so the apps may keep what the user leaves on them
    (card_state); without it a save is refused."""
    cards = [card for card in board.get("cards") or [] if isinstance(card, dict) and card.get("state")]
    if not cards or not isinstance(session_id, str) or not session_id:
        return
    try:
        from . import card_state

        store = card_state.CardStateStore(_home())
        for card in cards:
            store.declare(session_id, card)
    except Exception:  # noqa: BLE001 - the board still shows; its values just aren't kept
        logger.info("pluk_notify: an interactive card's values won't be kept", exc_info=True)


def _key(session_id: Any) -> str:
    return session_id if isinstance(session_id, str) else ""


def _remember(session_id: Any, board: dict[str, Any]) -> None:
    now = time.monotonic()
    with _lock:
        for key in [k for k, rows in _pending.items() if all(now - at > PENDING_S for at, _ in rows)]:
            del _pending[key]
        _pending.setdefault(_key(session_id), []).append((now, board))
        while len(_pending) > 256:
            del _pending[next(iter(_pending))]


def take(session_id: Any) -> list[dict[str, Any]]:
    """The boards this session's turn showed and its reply doesn't carry yet (taken: one reply carries them)."""
    now = time.monotonic()
    with _lock:
        rows = _pending.pop(_key(session_id), [])
    return [board for at, board in rows if now - at <= PENDING_S]


def with_boards(text: str, boards: list[dict[str, Any]], platform: Any = "") -> str:
    """The reply with each board's text after it: between its marks for our apps, alone elsewhere."""
    name = platform.strip().lower() if isinstance(platform, str) else ""
    keep_marks = name in MARKED_PLATFORMS or "pluk" in name
    parts = [text.rstrip()] if text and text.strip() else []
    for board in boards:
        if START.format(id=board["id"]) in text:
            continue  # already there
        parts.append(marked(board) if keep_marks else markdown(board))
    return "\n\n".join(parts)


def transform_llm_output(**kwargs: Any) -> Optional[str]:
    """The turn's reply with the boards it showed; None leaves it as it is (no board)."""
    text = kwargs.get("response_text")
    if not isinstance(text, str):
        return None
    try:
        boards = take(kwargs.get("session_id"))
        if not boards:
            return None
        return with_boards(text, boards, kwargs.get("platform"))
    except Exception:  # noqa: BLE001 - a hook must never break the turn
        logger.debug("pluk_notify: couldn't add a board to a reply", exc_info=True)
        return None


def pre_llm_call(**kwargs: Any) -> Optional[dict[str, str]]:
    """A new turn: boards an earlier turn showed and no reply took (another plugin's rewrite won) are not this one's;
    what the user changed on the chat's interactive cards since the bot last heard is the turn's context."""
    try:
        take(kwargs.get("session_id"))
    except Exception:  # noqa: BLE001
        pass
    session_id = kwargs.get("session_id")
    if not isinstance(session_id, str) or not session_id:
        return None
    try:
        from . import card_state

        note = card_state.CardStateStore(_home()).note(session_id)
    except Exception:  # noqa: BLE001 - a hook must never break the turn
        logger.debug("pluk_notify: couldn't read the chat's card changes", exc_info=True)
        return None
    return {"context": note} if note else None


def _has_hook(name: str) -> Optional[bool]:
    """Whether this Hermes knows the hook (its VALID_HOOKS); None when it can't say. register_hook takes an unknown
    name without a word, so the list is the only way to tell."""
    try:
        from hermes_cli import plugins

        valid = getattr(plugins, "VALID_HOOKS", None)
    except Exception:  # noqa: BLE001 - no Hermes here (tests) or an older layout
        return None
    if valid is None:
        return None
    try:
        return name in valid
    except TypeError:
        return None


def register(ctx: Any) -> None:
    """The pluk_show tool and the hooks that add its boards to the reply. Hermes caches its tool list, so the tool is
    offered on every platform (a check_fn reading the running session could hide it from chats); scheduled jobs and
    sub-agents are told by the description not to use it."""
    global _appends
    if not hasattr(ctx, "register_tool"):
        return
    known = _has_hook("transform_llm_output")
    if known is False:
        _appends = False
        logger.info("pluk_notify: this Hermes has no transform_llm_output hook; pluk_show asks the model for the text")
        try:
            ctx.register_hook("pre_llm_call", pre_llm_call)  # the interactive cards' changes still reach the bot
        except Exception:  # noqa: BLE001
            pass
    else:
        try:
            ctx.register_hook("transform_llm_output", transform_llm_output)
            try:
                ctx.register_hook("pre_llm_call", pre_llm_call)
            except Exception:  # noqa: BLE001 - the reply still takes them
                pass
            _appends = True
        except Exception:  # noqa: BLE001 - an older Hermes: the model writes the text itself
            _appends = False
            logger.info("pluk_notify: this Hermes has no transform_llm_output hook; pluk_show asks the model for the "
                        "text")
    tool = {"name": TOOL, "toolset": "pluk", "schema": SCHEMA, "handler": handler}
    try:
        try:
            ctx.register_tool(**tool, description=DESCRIPTION, emoji="\U0001F4CA")
        except TypeError:  # a Hermes without the display fields
            ctx.register_tool(**tool)
    except Exception:  # noqa: BLE001 - the notifications do not depend on the tool
        logger.info("pluk_notify: the pluk_show tool was not registered", exc_info=True)
