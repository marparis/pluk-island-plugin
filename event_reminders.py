"""A reminder before each event of the user's Google Calendar, pushed by the server (the idea comes from Redde,
goosehouse-llc/redde; this code is ours).

Off until the user turns it on in the app (settings "event_reminders"). Then one thread reads the next hours of the
calendar through calendar_today.py (Hermes' own google-workspace connection) every READ_S, and pushes a reminder
LEAD_S before each timed event: its title, time and place. No model is asked, nothing runs on the phone. Each event is
reminded once, under the store's lock, whichever Hermes process gets there first. All-day events are left out.
"""

from __future__ import annotations

import hashlib
import logging
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Optional

logger = logging.getLogger("hermes.plugins.pluk_notify")

FILE = "event_reminders.json"
LEAD_S = 30 * 60
READ_S = 10 * 60
WATCH_S = 60
AHEAD_S = 3 * 3600
KEEP_S = 2 * 86400
# A reminder whose moment passed by more than this (the server was off) is not sent late.
LATE_S = 10 * 60


def start_of(value: Any) -> Optional[float]:
    """A timed event's start (unix seconds); None for an all-day one ("YYYY-MM-DD") or a broken one."""
    if not isinstance(value, str) or "T" not in value:
        return None
    try:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if moment.tzinfo is None:
        return None
    return moment.timestamp()


def key_of(event: dict[str, Any]) -> str:
    return hashlib.sha256(f"{event.get('title')}\u0000{event.get('start')}".encode()).hexdigest()[:24]


def due(events_list: list[dict[str, Any]], now: float) -> list[tuple[str, dict[str, Any], float]]:
    """The events whose reminder moment came: (key, event, start)."""
    out = []
    for event in events_list:
        start = start_of(event.get("start"))
        if start is None:
            continue
        moment = start - LEAD_S
        if moment <= now < start and now - moment <= LATE_S:
            out.append((key_of(event), event, start))
    return out


def claim(folder: Path, keys: list[str], now: float) -> set[str]:
    """The keys not reminded yet, marked reminded under the lock."""
    from .store import _exclusive, _read_json, _write_json

    with _exclusive(folder):
        kept = _read_json(folder / FILE)
        kept = {k: v for k, v in (kept if isinstance(kept, dict) else {}).items() if isinstance(v, (int, float)) and now - v < KEEP_S}
        fresh = {k for k in keys if k not in kept}
        for k in fresh:
            kept[k] = now
        _write_json(folder / FILE, kept)
    return fresh


def reminder_event(event: dict[str, Any], start: float, zone: str, now: Optional[float] = None) -> dict[str, Any]:
    from . import events, unasked

    hour = unasked._local(start, zone).strftime("%H:%M")
    place = str(event.get("place") or "")
    title = f"{hour} · {event.get('title') or ''}" + (f" · {place}" if place else "")
    return events.build(events.TODO, identifier=events.event_id("event", key_of(event)), title=title, now=now)


def tick(enqueue: Callable[[dict[str, Any]], Any], reader: Callable[[str, str], dict[str, Any]], state: dict[str, Any],
         folder: Path, settings: dict[str, Any], now: float) -> int:
    """One look: reads the calendar when it is time, sends the reminders that came. How many went."""
    if not settings.get("event_reminders"):
        state.clear()
        return 0
    if now - state.get("read_at", 0) >= READ_S:
        start = datetime.fromtimestamp(now, timezone.utc)
        answer = reader(start.isoformat(), (start + timedelta(seconds=AHEAD_S)).isoformat())
        state["events"] = (answer.get("events") or []) if isinstance(answer, dict) else []
        state["read_at"] = now
    found = due(state.get("events") or [], now)
    if not found:
        return 0
    fresh = claim(folder, [k for k, _, _ in found], now)
    sent = 0
    for key, event, start in found:
        if key in fresh:
            enqueue(reminder_event(event, start, settings.get("zone") or "", now))
            sent += 1
    return sent


_watch: Optional[threading.Thread] = None
_stop = threading.Event()  # the running thread's own: a new thread gets a new one


def start_watch(enqueue: Callable[[dict[str, Any]], Any]) -> None:
    """Looks every WATCH_S; reads the calendar only while the user has the reminders on."""
    global _watch, _stop
    if _watch is not None and _watch.is_alive():
        return
    stop = _stop = threading.Event()
    state: dict[str, Any] = {}

    def run() -> None:
        from . import calendar_today, unasked
        from .store import Store

        while not stop.wait(WATCH_S):
            try:
                store = Store()
                tick(enqueue, calendar_today.read, state, store.folder, store.settings(), time.time())
                # the same look sums up what came hushed when the quiet hours end (unasked.py): a file read, no network
                held = unasked.recap_due(store.folder)
                if held:
                    enqueue(unasked.recap_event(held))
            except Exception:  # noqa: BLE001 - the next look tries again
                logger.debug("pluk_notify: the event reminders failed once", exc_info=True)

    _watch = threading.Thread(target=run, name="pluk-notify-events", daemon=True)
    _watch.start()


def stop_watch() -> None:
    global _watch
    _stop.set()
    _watch = None  # a start that follows at once starts a new one, even while this one ends
