"""Boards kept in the Brief (idea 13 of docs/PLAN_VEILLE_2026-12-19.md, lot 5c): the user pins a board pluk_show drew
in a chat, and Pulse brings it up to date at the rhythm the user picked (once a day by default, once a week, or never).

A pin keeps the board, its title, what the user asked for when the board was made (their message of that turn, read
from Hermes' transcript, or sent by the app when the transcript can't say), the chat and profile it came from, its
rhythm, when it was last brought up to date and what went wrong last time. At most MAX_PINS, one per host, in Pulse's
store (Pulse is one per host, in the Dashboard's Hermes home).

How a pin is refreshed: Pulse's loop (pulse.tick, one new model turn per tick) sends one hidden turn, kind BOARD, into
a hidden chat of its own ("PLUK boards", never listed), asking to rebuild the board with pluk_show: the same request,
the board as it is now, "same layout". A new hidden chat is made each local day and the day before's is archived
(ended on a Hermes that can't archive), so the chat's history stays one day's refreshes and TURN_TOKENS stays a fair
estimate. It is an attempt like Pulse's other turns
(pulse_delivery), so:
- Pulse's note hook knows the turn and gives it BOARD_NOTE; its tool hook lets it call pluk_show and make Pulse's
  look-ups (pulse_tools, with the web), nothing else, and never a calendar suggestion;
- its text holds the tag and the word "Pulse", so the memory fence (pulse/memory_fence.py) keeps it out of Hermes'
  memory and background review;
- its reply never pushes (pulse.pushes only pushes a follow-up, a brief, a moment or a report).
The board the turn draws is caught as the tool returns (``after_tool``, from Pulse's post_tool_call) and replaces the
pin's board once the attempt is over (``settle``); the pin keeps its id. A turn that draws nothing leaves the old
board and says why in ``error``.

The turn runs in the Dashboard's own profile (Pulse's), whatever profile the board came from: Pulse's note, tool limits
and memory fence read the store of the profile the turn runs in, and Pulse's store is the Dashboard's, so a turn in
another profile would go unfenced. A pin from another profile says so (``view``: ``refreshed_in`` and ``note``).

When: a daily pin once per local day, a weekly one seven days after the last, never at night, never on a quiet day
or spell (pulse_quiet), and only within the follow-up checks' daily token budget, which refreshes count against
(an estimate: the ask, the board and a fixed share for the chat's own context, TURN_TOKENS). "Refresh now" from the
apps goes at the next tick (wake), night or quiet day included (the user asked), budget still counted. Pulse must be on:
with it off nothing is refreshed, the pins stay as they were.
"""

from __future__ import annotations

import json
import logging
import re
import secrets
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)

KEY = "board_pins"
# The hidden chat refresh turns go into (its stored id).
CHAT = "board_chat"
# The local day that chat was made (a new one each day).
CHAT_DAY = "board_chat_day"
CHAT_TITLE = "PLUK boards"
KIND = "board"
MAX_PINS = 12
CADENCES = ("off", "daily", "weekly")
DEFAULT_CADENCE = "daily"
WEEK_S = 7 * 86400.0
# A weekly pin may go this much early, so a refresh at 08:05 one week is due at 08:00 the next.
SLACK_S = 3600.0
# After a refresh that failed, the next try waits this long (a manual one doesn't).
RETRY_S = 3 * 3600.0
REQUEST_MAX = 2000
TITLE_MAX = 80
# The board as the ask carries it, at most (a bigger board goes without its cards' content: the request alone).
BOARD_TEXT_MAX = 12000
# What a refresh turn costs beyond its own words: the chat's system prompt, tools and history (an estimate).
TURN_TOKENS = 8000
# pluk_show calls a refresh turn may make (one, and two to fix what the tool refused).
SHOW_CALLS = 3
ERROR_MAX = 200
PIN_ID = re.compile(r"^pin-[0-9a-f]{12}$")
BOARD_ID = re.compile(r"^pb-[0-9a-f]{16}$")

ASK_TEXT = (
    "Pulse board refresh {tag}. Bring a board the user pinned in their Brief up to date.\n\n"
    "What the user asked for when the board was made:\n{request}\n\n"
    "The board as it is now ({when}). Keep its title, layout, kinds, card titles and order; change only what is new:\n"
    "{board}"
)
BOARD_NOTE = (
    "This turn was started by Pulse, the plugin that keeps the boards the user pinned up to date, not by the user. "
    "Get today's data, then call pluk_show once with the whole board: the same title, layout and cards, the values "
    "brought up to date, no follow-ups. Then reply with one short line. If you can't get fresh data, don't call "
    "pluk_show: reply with one line saying why. Don't bring up anything else."
)
LOOK_NOTE = " You may look things up first, at most {limit} times: {uses}. Every other tool is blocked."
NO_LOOK_NOTE = " Every tool but pluk_show is blocked."
SHOW_CAP_BLOCK = "That's as many boards as a refresh draws: reply with one line."
NO_ADDS_BLOCK = "A board's refresh doesn't add to the calendar or reminders: draw the board."

_lock = threading.Lock()
_shows: dict[str, int] = {}


class PinError(Exception):
    def __init__(self, message: str, status: int = 400, code: str = "invalid") -> None:
        super().__init__(message)
        self.status = status
        self.code = code


# Reading and writing the pins ------------------------------------------------------------------------------------

def _pulse() -> Any:
    from .pulse import pulse

    return pulse


def pins(pulse_store: Any) -> list[dict[str, Any]]:
    stored = pulse_store.get(KEY)
    return [pin for pin in stored if isinstance(pin, dict) and PIN_ID.match(str(pin.get("id") or ""))] \
        if isinstance(stored, list) else []


def _change(pulse_store: Any, change: Callable[[list[dict[str, Any]]], Any]) -> Any:
    """Applies ``change`` to a fresh copy of the pins and writes it only if nobody wrote in between (Pulse's swap);
    ``change`` returns what the caller gets, and may raise to write nothing."""
    for _ in range(20):
        old = pulse_store.get(KEY)
        current = json.loads(json.dumps(pins(pulse_store)))
        result = change(current)
        if pulse_store.swap(KEY, old, current):
            return result
        time.sleep(0.01)
    raise PinError("the pins changed too often to write", status=409, code="busy")


def _find(rows: list[dict[str, Any]], pin_id: Any) -> dict[str, Any]:
    for pin in rows:
        if pin.get("id") == pin_id:
            return pin
    raise PinError("no such pin", status=404, code="not_found")


def _own_profile() -> str:
    """The profile refresh turns run in: the Dashboard's own (Pulse's)."""
    try:
        from .pulse import work_broker

        return work_broker.profile_of(Path(_pulse().get_hermes_home()))
    except Exception:  # noqa: BLE001
        return "default"


def view(pin: dict[str, Any]) -> dict[str, Any]:
    """What the apps get of a pin."""
    refresh = pin.get("refresh") if isinstance(pin.get("refresh"), dict) else None
    own = _own_profile()
    profile = pin.get("profile") or ""
    elsewhere = bool(profile) and profile.lower() != own.lower()
    note = (f"Refreshed in the {own} profile (Pulse's), not in {profile}: the refresh uses {own}'s tools, skills and "
            f"memory." if elsewhere else "")
    return {"id": pin["id"], "refreshed_in": own, "note": note, "title": pin.get("title") or "",
            "board": pin.get("board") or {},
            "request": pin.get("request") or "", "session_id": pin.get("session_id") or "",
            "profile": pin.get("profile") or "", "cadence": pin.get("cadence") or DEFAULT_CADENCE,
            "pinned_at": pin.get("pinned_at"), "refreshed_at": pin.get("refreshed_at"),
            "error": pin.get("error") or "", "refreshing": refresh is not None,
            "source_board": pin.get("source_board") or ""}


def listing(pulse_store: Any) -> dict[str, Any]:
    return {"pins": [view(pin) for pin in pins(pulse_store)], "max": MAX_PINS, "cadences": list(CADENCES),
            "pulse_on": bool(pulse_store.get("enabled"))}


# Pinning ------------------------------------------------------------------------------------------------------------

def _clip(text: Any, limit: int) -> str:
    return " ".join(text.split())[:limit].strip() if isinstance(text, str) else ""


def _profile_home(home: Path, profile: str) -> Path:
    if not profile or profile == "default":
        root = home.parent.parent if home.parent.name == "profiles" else home
        return root
    try:
        from .pulse import pulse_report

        for name, path in pulse_report.profile_homes(home):
            if name == profile:
                return path
    except Exception:  # noqa: BLE001 - the Dashboard's own home then
        logger.debug("pluk_notify: couldn't list the profiles for a pin", exc_info=True)
    if Path(home).name == profile:
        return Path(home)
    raise PinError("no such profile", status=404, code="no_profile")


def from_transcript(home: Path, session_id: str, board_id: str) -> Optional[tuple[dict[str, Any], str]]:
    """The board pluk_show drew in the chat (its tool row), and the user's message of that turn; None when the chat's
    rows don't have it."""
    from .pulse import pulse_hermes as hermes

    rows = hermes._run(home, (
        "WITH RECURSIVE chain(id) AS (SELECT ? UNION SELECT s.id FROM sessions s JOIN chain c "
        "ON s.parent_session_id = c.id) "
        "SELECT id, session_id, content FROM messages WHERE session_id IN (SELECT id FROM chain) AND role = 'tool' "
        "AND instr(content, ?) > 0 ORDER BY id DESC LIMIT 5"), (session_id, board_id))
    for row in rows:
        try:
            answer = json.loads(row["content"]) if isinstance(row["content"], str) else None
        except ValueError:
            continue
        board = answer.get("board") if isinstance(answer, dict) and answer.get("ok") is True else None
        if not isinstance(board, dict) or board.get("id") != board_id:
            continue
        user = hermes.user_row_before(home, chat_id=row["session_id"], before_id=row["id"], max_chars=REQUEST_MAX)
        said = user["content"] if user is not None and isinstance(user["content"], str) else ""
        return board, said
    return None


def checked_board(raw: Any) -> dict[str, Any]:
    """A board the app sent, checked again the way pluk_show checks one; it keeps its id."""
    from . import show_cards

    if not isinstance(raw, dict):
        raise PinError("the board is missing")
    board, notes = show_cards.check({key: raw.get(key) for key in ("title", "cards", "layout", "next")})
    if board is None:
        raise PinError("the board isn't one PLUK draws: " + "; ".join(notes[:3]))
    if isinstance(raw.get("id"), str) and BOARD_ID.match(raw["id"]):
        board["id"] = raw["id"]
    return board


def pin(pulse_store: Any, home: Path, body: dict[str, Any], now: Optional[float] = None) -> dict[str, Any]:
    """Pins a board from a chat: {board_id, session_id, profile?, request?, board?}. The board and the user's message
    come from the chat's rows; ``board`` and ``request`` from the app only when the rows don't have them. The same
    board twice is one pin."""
    now = time.time() if now is None else now
    board_id = body.get("board_id")
    session_id = body.get("session_id")
    profile = _clip(body.get("profile"), 64)
    if not isinstance(board_id, str) or not BOARD_ID.match(board_id):
        raise PinError("board_id must name a board (pb-...)")
    if not isinstance(session_id, str) or not session_id.strip() or len(session_id) > 200:
        raise PinError("session_id is needed")
    found = None
    try:
        found = from_transcript(_profile_home(Path(home), profile), session_id.strip(), board_id)
    except PinError:
        raise
    except Exception:  # noqa: BLE001 - unreadable rows: what the app sent
        logger.debug("pluk_notify: couldn't read the board's chat", exc_info=True)
    if found is not None:
        board, said = found
    else:
        board, said = checked_board(body.get("board")), ""
        if board["id"] != board_id:
            raise PinError("the board sent isn't the one named")
    request = _clip(said, REQUEST_MAX) or _clip(body.get("request"), REQUEST_MAX) or _clip(board.get("title"), TITLE_MAX)
    if not request:
        raise PinError("what the board was made for is unknown: send request")
    board = {key: value for key, value in board.items() if key != "next"}  # a pin's board has no follow-ups to tap

    def change(rows: list[dict[str, Any]]) -> dict[str, Any]:
        for row in rows:
            if row.get("source_board") == board_id:
                return row
        if len(rows) >= MAX_PINS:
            raise PinError(f"at most {MAX_PINS} boards are pinned: remove one first", status=409, code="full")
        row = {"id": "pin-" + secrets.token_hex(6), "board": board, "source_board": board_id,
               "title": _clip(board.get("title"), TITLE_MAX) or _clip(request, TITLE_MAX), "request": request,
               "session_id": session_id.strip(), "profile": profile, "cadence": DEFAULT_CADENCE, "pinned_at": now,
               "refreshed_at": now, "error": "", "refresh": None, "asked_at": None}
        rows.append(row)
        return row

    return view(_change(pulse_store, change))


def unpin(pulse_store: Any, pin_id: str) -> None:
    def change(rows: list[dict[str, Any]]) -> None:
        rows.remove(_find(rows, pin_id))

    _change(pulse_store, change)


def set_cadence(pulse_store: Any, pin_id: str, cadence: Any) -> dict[str, Any]:
    if cadence not in CADENCES:
        raise PinError(f"cadence is one of {', '.join(CADENCES)}")

    def change(rows: list[dict[str, Any]]) -> dict[str, Any]:
        row = _find(rows, pin_id)
        row["cadence"] = cadence
        return row

    return view(_change(pulse_store, change))


def ask_refresh(pulse_store: Any, home: Any, pin_id: str, now: Optional[float] = None) -> dict[str, Any]:
    """"Refresh now": the next tick sends it. Refused while Pulse is off, or when the day's budget is spent."""
    now = time.time() if now is None else now
    if not pulse_store.get("enabled"):
        raise PinError("Pulse is off: boards are refreshed by Pulse", status=409, code="pulse_off")
    if not _budget_left(pulse_store, home, now, _find(pins(pulse_store), pin_id)):
        raise PinError("today's Pulse budget is spent: the board is refreshed tomorrow", status=409, code="budget")

    def change(rows: list[dict[str, Any]]) -> dict[str, Any]:
        row = _find(rows, pin_id)
        if row.get("refresh") is None:
            row["asked_at"] = now
        return row

    row = view(_change(pulse_store, change))
    try:
        _pulse().wake()
    except Exception:  # noqa: BLE001 - the next tick takes it anyway
        pass
    return row


# When ---------------------------------------------------------------------------------------------------------------

def _day(now: float, zone: Any) -> str:
    return datetime.fromtimestamp(now, zone).strftime("%Y-%m-%d")


def due(pin: dict[str, Any], now: float, zone: Any) -> bool:
    """Whether a pin's rhythm says it's time (asked ones aside)."""
    cadence = pin.get("cadence") or DEFAULT_CADENCE
    last = pin.get("refreshed_at")
    last = float(last) if isinstance(last, (int, float)) and not isinstance(last, bool) else 0.0
    tried = pin.get("tried_at")
    if pin.get("error") and isinstance(tried, (int, float)) and now - tried < RETRY_S:
        return False
    if cadence == "daily":
        return _day(now, zone) > _day(last, zone)
    if cadence == "weekly":
        return now - last >= WEEK_S - SLACK_S
    return False


def _estimate(text: str, board: Any) -> int:
    return TURN_TOKENS + (len(text) + 2 * len(json.dumps(board or {}, ensure_ascii=False))) // 4


def _budget_left(pulse_store: Any, home: Any, now: float, pin: dict[str, Any]) -> bool:
    pulse = _pulse()
    day = _day(now, pulse.report_zone(pulse_store, Path(home), now))
    used, cap = pulse._spent_today(pulse_store, "followup", day)
    return used + _estimate(pin.get("request") or "", pin.get("board")) <= cap


def _spend(pulse_store: Any, home: Path, now: float, tokens: int) -> None:
    pulse = _pulse()
    day = _day(now, pulse.report_zone(pulse_store, home, now))
    used, _ = pulse._spent_today(pulse_store, "followup", day)
    pulse_store.set("followup_today", {"day": day, "tokens": used + tokens})


# The refresh turn ----------------------------------------------------------------------------------------------------

def ask_text(pin: dict[str, Any], zone: Any) -> Callable[[str], str]:
    board = {key: value for key, value in (pin.get("board") or {}).items() if key not in ("id", "v", "next")}
    shown = json.dumps(board, ensure_ascii=False)
    if len(shown) > BOARD_TEXT_MAX:
        shown = json.dumps({key: board.get(key) for key in ("title", "layout") if board.get(key)}
                           | {"cards": [{"type": card.get("type"), "title": card.get("title")}
                                        for card in board.get("cards") or [] if isinstance(card, dict)]},
                           ensure_ascii=False)
    last = pin.get("refreshed_at")
    when = (datetime.fromtimestamp(last, zone).strftime("%Y-%m-%d %H:%M")
            if isinstance(last, (int, float)) and not isinstance(last, bool) else "unknown")
    request = pin.get("request") or pin.get("title") or ""
    return lambda tag: ASK_TEXT.format(tag=tag, request=request, when=f"as of {when}", board=shown)


def note(look: bool, uses: str, limit: int) -> str:
    return BOARD_NOTE + (LOOK_NOTE.format(limit=limit, uses=uses) if look else NO_LOOK_NOTE)


def show_verdict(session_id: str, turn_id: Any) -> Optional[dict[str, str]]:
    """pluk_show on a refresh turn: allowed a few times (pulse.pre_tool_call asks)."""
    key = f"{session_id}\n{turn_id}"
    with _lock:
        _shows[key] = _shows.get(key, 0) + 1
        while len(_shows) > 256:
            _shows.pop(next(iter(_shows)))
        if _shows[key] > SHOW_CALLS:
            return {"action": "block", "message": SHOW_CAP_BLOCK}
    return None


def _sender(pulse_store: Any, home: Path, item_id: str, attempt_id: str) -> Callable[[str, str], Any]:
    """Sends the ask into Pulse's hidden boards chat of the day, making it the day's first time (work_broker, as a
    bot's workstream is made: hidden, on this profile)."""
    pulse = _pulse()
    from .pulse import pulse_host as host
    from .pulse import work_broker

    model = pulse.turn_model(pulse_store)

    def send(chat_id: str, body: str) -> Any:
        broker = work_broker.Broker(home)
        try:
            if chat_id:
                status, _ = broker.send(chat_id, body, how="after")
                return host.Sent(True, "streaming" if status in ("started", "redirected") else "queued", status)

            def made(stored: str) -> None:
                pulse_store.set(CHAT, stored)
                pulse_store.set(CHAT_DAY, _today(pulse_store, home, time.time()))
                pulse_store.update_attempt(attempt_id, session_key=stored)

            broker.start(title=CHAT_TITLE, prompt=body, idempotency_key=f"pluk-boards-{item_id}", created=made,
                         model=model)
            return host.Sent(True, "streaming", "made the boards chat")
        except work_broker.BrokerError as error:
            if chat_id and not getattr(error, "submitted", False):
                pulse_store.set(CHAT, "")  # gone or unreadable: the next refresh makes a new one
            return host.Sent(False, "", f"the boards chat refused it: {str(error)[:120]}")

    return send


def _today(pulse_store: Any, home: Path, now: float) -> str:
    return _day(now, _pulse().report_zone(pulse_store, home, now))


def _retire(home: Path, chat_id: str) -> None:
    """The day before's boards chat: archived the way Hermes' idle sweep archives (a newer Hermes), else ended. It is
    hidden either way; what can't be done leaves it as it is."""
    try:
        from .pulse import hermes_store

        db = hermes_store.open_store(home)
    except Exception:  # noqa: BLE001
        logger.debug("pluk_notify: couldn't open the store to archive the boards chat", exc_info=True)
        return
    try:
        archive = getattr(db, "_auto_archive_lineage", None)
        end = getattr(db, "end_session", None)
        if callable(archive):
            archive(chat_id)
        elif callable(end):
            end(chat_id, "pluk_boards_new_day")
    except Exception:  # noqa: BLE001
        logger.debug("pluk_notify: couldn't archive the boards chat", exc_info=True)
    finally:
        close = getattr(db, "close", None)
        if callable(close):
            try:
                close()
            except Exception:  # noqa: BLE001
                pass


def _chat_id(pulse_store: Any, home: Path, day: str = "") -> str:
    """Today's boards chat, or "" to make one: the day before's is archived and left."""
    chat_id = pulse_store.get(CHAT)
    if not isinstance(chat_id, str) or not chat_id:
        return ""
    if day and pulse_store.get(CHAT_DAY) != day:
        _retire(home, chat_id)
        pulse_store.set(CHAT, "")
        return ""
    try:
        from .pulse import pulse_hermes as hermes

        rows = hermes._run(home, "SELECT id FROM sessions WHERE id = ? AND archived = 0", (chat_id,))
    except Exception:  # noqa: BLE001 - can't tell: keep it, the send says
        return chat_id
    if not rows:
        pulse_store.set(CHAT, "")
        return ""
    return chat_id


def busy(pulse_store: Any) -> bool:
    return any(row.get("kind") == KIND for row in pulse_store.in_flight())


def maybe_refresh(pulse_store: Any, home: Path, now: float) -> bool:
    """Sends the next refresh that is asked for or due; True when one went. One at a time."""
    rows = pins(pulse_store)
    if not rows or busy(pulse_store) or any(isinstance(row.get("refresh"), dict) for row in rows):
        return False
    pulse = _pulse()
    from .pulse import pulse_hours as hours
    from .pulse import pulse_quiet as quiet

    zone = pulse.report_zone(pulse_store, home, now)
    asked = sorted((row for row in rows if row.get("asked_at")), key=lambda row: row["asked_at"])
    picked = asked[0] if asked else None
    if picked is None:
        if hours.is_night(pulse_store, zone, now) or quiet.why(pulse_store, zone, now):
            return False
        due_rows = sorted((row for row in rows if due(row, now, zone)), key=lambda row: row.get("refreshed_at") or 0)
        picked = due_rows[0] if due_rows else None
    if picked is None:
        return False
    if not _budget_left(pulse_store, home, now, picked):
        def held(rows_now: list[dict[str, Any]]) -> None:
            row = _find(rows_now, picked["id"])
            row.update(asked_at=None, tried_at=now, error="today's Pulse budget is spent")
        _change(pulse_store, held)
        return False
    item_id = uuid.uuid4().hex
    attempt_id = f"{item_id}:1"
    text = ask_text(picked, zone)
    estimate = _estimate(text("p00000000-1"), picked.get("board"))

    def started(rows_now: list[dict[str, Any]]) -> None:
        row = _find(rows_now, picked["id"])
        row.update(asked_at=None, tried_at=now,
                   refresh={"item_id": item_id, "attempt_id": attempt_id, "started_at": now, "tokens": estimate})

    _change(pulse_store, started)
    from .pulse import pulse_delivery as delivery

    day = _day(now, zone)
    delivery.submit(pulse_store, _sender(pulse_store, home, item_id, attempt_id), kind=KIND,
                    chat_id=_chat_id(pulse_store, home, day), text=text, item_id=item_id)
    return True


def after_tool(attempt: Optional[dict[str, Any]], tool_name: Any, result: Any) -> None:
    """A refresh turn's pluk_show answer: its board waits on the pin until the turn is over (``settle``)."""
    from . import show_cards

    if not attempt or attempt.get("kind") != KIND or tool_name != show_cards.TOOL:
        return
    try:
        answer = json.loads(result) if isinstance(result, str) else result
    except ValueError:
        return
    board = answer.get("board") if isinstance(answer, dict) and answer.get("ok") is True else None
    if not isinstance(board, dict) or not BOARD_ID.match(str(board.get("id") or "")):
        return
    pulse_store = _pulse().open_store()
    item_id = attempt.get("item_id")

    def change(rows: list[dict[str, Any]]) -> None:
        for row in rows:
            refresh = row.get("refresh")
            if isinstance(refresh, dict) and refresh.get("item_id") == item_id:
                refresh["board"] = {key: value for key, value in board.items() if key != "next"}

    _change(pulse_store, change)


def settle(pulse_store: Any, home: Path, now: float) -> None:
    """Pins whose refresh turn is over take the board it drew, or keep theirs and say why."""
    rows = [row for row in pins(pulse_store) if isinstance(row.get("refresh"), dict)]
    if not rows:
        return
    from .pulse import pulse_store as store

    pulse_store.trim_finished(KIND)
    done: dict[str, tuple[str, str, int]] = {}
    for row in rows:
        refresh = row["refresh"]
        attempt = pulse_store.attempt(str(refresh.get("attempt_id") or ""))
        if attempt is None:
            if now - float(refresh.get("started_at") or 0) > 600:
                done[row["id"]] = ("", "the refresh was never sent", 0)
            continue
        if attempt["state"] in store.IN_FLIGHT:
            continue
        tokens = int(refresh.get("tokens") or 0) if attempt["state"] in (store.DELIVERED, store.FAILED) else 0
        if isinstance(refresh.get("board"), dict):
            done[row["id"]] = ("board", "", tokens)
        elif attempt["state"] == store.DELIVERED:
            done[row["id"]] = ("", _clip(attempt.get("detail"), ERROR_MAX) or "no board came back", tokens)
        else:
            done[row["id"]] = ("", _clip(attempt.get("detail"), ERROR_MAX) or attempt["state"], tokens)
    if not done:
        return
    spent = sum(tokens for _, _, tokens in done.values())

    def change(rows_now: list[dict[str, Any]]) -> None:
        for row in rows_now:
            if row["id"] not in done or not isinstance(row.get("refresh"), dict):
                continue
            outcome, error, _ = done[row["id"]]
            if outcome == "board":
                board = row["refresh"]["board"]
                row.update(board=board, title=_clip(board.get("title"), TITLE_MAX) or row.get("title") or "",
                           refreshed_at=now, error="")
            else:
                row["error"] = error
            row["refresh"] = None

    _change(pulse_store, change)
    if spent:
        _spend(pulse_store, home, now, spent)
