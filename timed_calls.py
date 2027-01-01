"""A call at a set time (docs/PLAN_VEILLE_2026-12-28.md lot 6): "call me at 16:54", "call me in 20 minutes".

The agent gives pluk_call_user an `at` or an `in_minutes`; the call is kept here, and the server itself rings when its
moment comes: one thread looks at a small file, the phone watches nothing. Only while the user has calls on, never
for an agent they barred, and within the same caps as any call (per hour, per day). A call whose moment passed while
the server was off is not rung late. The app lists the calls that wait and removes one (timed_calls_api.py).
"""

from __future__ import annotations

import logging
import re
import secrets
import threading
import time
from datetime import timedelta
from pathlib import Path
from typing import Any, Callable, Optional

logger = logging.getLogger("hermes.plugins.pluk_notify")

FILE = "timed_calls.json"
MAX_WAITING = 10
MAX_AHEAD_S = 24 * 3600
MAX_MINUTES = 24 * 60
# A call whose moment passed by more than this (the server was off) is dropped, not rung late.
LATE_S = 10 * 60
WATCH_S = 15
# Any call, asked now or for later: this many in one hour at most.
CALLS_PER_HOUR = 6

_AT = re.compile(r"^\s*(\d{1,2})\s*(?::|h|H)\s*(\d{2})?\s*$")


class TimedError(Exception):
    def __init__(self, code: str, note: str):
        super().__init__(note)
        self.code = code
        self.note = note


def due_at(at: Any, in_minutes: Any, now: float, zone: str) -> Optional[float]:
    """The moment asked for (seconds since 1970): `in_minutes` from now, or the next time the user's clock shows
    `at` ("16:54", "16h54", "7h"). None when neither is a moment within a day."""
    from . import unasked

    if in_minutes is not None and not isinstance(in_minutes, bool):
        try:
            minutes = float(in_minutes)
        except (TypeError, ValueError):
            return None
        if not 1 <= minutes <= MAX_MINUTES:
            return None
        return now + minutes * 60
    if not isinstance(at, str):
        return None
    found = _AT.match(at)
    if not found:
        return None
    hour, minute = int(found.group(1)), int(found.group(2) or 0)
    if hour > 23 or minute > 59:
        return None
    local = unasked._local(now, zone)
    moment = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if moment.timestamp() <= now:
        moment = moment + timedelta(days=1)
    return moment.timestamp()


def _rows(folder: Path) -> list[dict[str, Any]]:
    from .store import _read_json

    value = _read_json(folder / FILE)
    rows = value.get("calls") if isinstance(value, dict) else None
    return [r for r in (rows if isinstance(rows, list) else []) if isinstance(r, dict) and isinstance(r.get("due"), (int, float))]


def keep(folder: Path, session_id: str, profile: str, reason: str, title: str, due: float, now: float) -> dict[str, Any]:
    """Keeps one call for later. A session has one call waiting: a new one replaces it."""
    from .store import _exclusive, _write_json

    if not now < due <= now + MAX_AHEAD_S:
        raise TimedError("bad_time", "A call can be set for a moment within the next 24 hours.")
    with _exclusive(folder):
        rows = [r for r in _rows(folder) if r.get("session_id") != session_id and now - float(r["due"]) <= LATE_S]
        if len(rows) >= MAX_WAITING:
            raise TimedError("too_many", f"{MAX_WAITING} calls already wait. The user can remove one in PLUK Island, Settings > Notifications.")
        call = {"id": secrets.token_hex(8), "session_id": str(session_id)[:512], "profile": str(profile)[:64],
                "reason": str(reason)[:300], "title": str(title)[:200], "due": float(due), "asked": float(now)}
        rows.append(call)
        _write_json(folder / FILE, {"calls": sorted(rows, key=lambda r: r["due"])})
    return call


def waiting(folder: Path, now: float) -> list[dict[str, Any]]:
    """The calls that wait, soonest first, as the app shows them."""
    return [{k: r.get(k) for k in ("id", "profile", "session_id", "title", "reason", "due")}
            for r in sorted(_rows(folder), key=lambda r: r["due"]) if now - float(r["due"]) <= LATE_S]


def remove(folder: Path, ident: Any) -> bool:
    from .store import _exclusive, _write_json

    if not isinstance(ident, str) or not re.fullmatch(r"[0-9a-f]{16}", ident):
        return False
    with _exclusive(folder):
        rows = _rows(folder)
        left = [r for r in rows if r.get("id") != ident]
        if len(left) == len(rows):
            return False
        _write_json(folder / FILE, {"calls": left})
    return True


def take_due(folder: Path, now: float) -> list[dict[str, Any]]:
    """The calls whose moment came, taken once under the lock (two Hermes processes ring once). Those that are too
    late are dropped with them, and not returned."""
    from .store import _exclusive, _write_json

    if not (folder / FILE).exists():
        return []
    with _exclusive(folder):
        rows = _rows(folder)
        due = [r for r in rows if float(r["due"]) <= now]
        if not due:
            return []
        _write_json(folder / FILE, {"calls": [r for r in rows if float(r["due"]) > now]})
    return [r for r in due if now - float(r["due"]) <= LATE_S]


def in_last_hour(store: Any, now: float) -> int:
    return len(store.calls_after(now - 3600))


def ring(call: dict[str, Any], store: Any, enqueue: Callable[[dict[str, Any]], Any], now: float, per_day: int) -> bool:
    """Rings one call whose moment came, if the user still allows it. True when it rang."""
    from . import events

    settings = store.settings()
    profile = str(call.get("profile") or "")
    if not settings["calls"] or profile in settings.get("calls_off", []):
        logger.info("pluk_notify: a timed call was dropped: calls are off")
        return False
    if store.calls_today(now) >= per_day or in_last_hour(store, now) >= CALLS_PER_HOUR:
        logger.info("pluk_notify: a timed call was dropped: too many calls already")
        return False
    session_id = str(call.get("session_id") or "")
    identifier = events.event_id("call", session_id, int(now))
    title = str(call.get("title") or "")
    why = str(call.get("reason") or "")
    store.count_call(now)
    store.note_call(now, {"id": identifier, "profile": profile, "session_id": session_id, "title": title, "reason": why})
    logger.info("pluk_notify: a timed call rings now (event %s)", identifier[:16])
    enqueue(events.build(events.CALL, identifier=identifier, profile=profile, session_id=session_id, platform="", title=title, body=why))
    return True


def tick(folder: Path, store: Any, enqueue: Callable[[dict[str, Any]], Any], now: float, per_day: int) -> int:
    return sum(1 for call in take_due(folder, now) if ring(call, store, enqueue, now, per_day))


_watch: Optional[threading.Thread] = None
_stop = threading.Event()  # the running thread's own: a new thread gets a new one


def start_watch(enqueue: Callable[[dict[str, Any]], Any]) -> None:
    """Looks every WATCH_S at one small file; nothing else, and nothing at all while no call waits."""
    global _watch, _stop
    if _watch is not None and _watch.is_alive():
        return
    stop = _stop = threading.Event()

    def run() -> None:
        from .hooks import CALLS_PER_DAY
        from .store import Store

        while not stop.wait(WATCH_S):
            try:
                store = Store()
                tick(store.folder, store, enqueue, time.time(), CALLS_PER_DAY)
            except Exception:  # noqa: BLE001 - the next look tries again
                logger.debug("pluk_notify: the timed calls failed once", exc_info=True)

    _watch = threading.Thread(target=run, name="pluk-notify-timed-calls", daemon=True)
    _watch.start()


def stop_watch() -> None:
    global _watch
    _stop.set()
    _watch = None  # a start that follows at once starts a new one, even while this one ends
