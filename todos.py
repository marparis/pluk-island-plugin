"""The user's tasks, kept by the plugin for the Brief's "Today" card, the apps and the agents.

One list per host, in the plugin's folder (todos.json, under the store's lock, shared by every Hermes process). An item
is a short text, done or not, with an optional day and time. The apps add, tick and remove items (dashboard routes
/todos); an agent does the same with its pluk_todo tool ("add milk to my list"). An item with a time is reminded at that
time by a push the server sends itself, without asking any model (the reminder watch below): no model call, nothing on
the phone in the background. The idea comes from Redde (goosehouse-llc/redde); this code is ours.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger("hermes.plugins.pluk_notify")

FILE = "todos.json"
KEY = "todos"
MAX_OPEN = 300
MAX_TEXT = 200
# A done item stays this long (the apps show it ticked), then goes.
KEEP_DONE_S = 30 * 86400
# A reminder missed by more than this (the server was off) is not sent late.
LATE_S = 6 * 3600
WATCH_S = 30
TOOL = "pluk_todo"

_DAY = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_TIME = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
_ID = re.compile(r"^[0-9a-f]{12}$")
_ZONE = re.compile(r"^[A-Za-z][A-Za-z0-9_+\-/]{0,63}$")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


class TodoError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def _folder(folder: Path | None) -> Path:
    if folder is not None:
        return Path(folder)
    from .store import data_dir

    return data_dir()


def _clean_text(value: Any) -> str:
    if not isinstance(value, str):
        raise TodoError("`text` must be words")
    text = _CONTROL.sub(" ", value).strip()
    text = re.sub(r"\s+", " ", text)[:MAX_TEXT]
    if not text:
        raise TodoError("`text` is empty")
    return text


def _zone(value: Any) -> str | None:
    if not isinstance(value, str) or not _ZONE.match(value):
        return None
    try:
        from zoneinfo import ZoneInfo

        ZoneInfo(value)
        return value
    except Exception:  # noqa: BLE001 - an unknown zone is no zone
        return None


def parse_due(value: Any) -> tuple[str | None, str | None]:
    """ "YYYY-MM-DD" or "YYYY-MM-DD HH:MM" (or with a T), "" or None for none. Raises TodoError on anything else."""
    if value is None or value == "":
        return None, None
    if not isinstance(value, str):
        raise TodoError("`due` must be YYYY-MM-DD or YYYY-MM-DD HH:MM")
    parts = value.strip().replace("T", " ").split(" ")
    day = parts[0]
    hour = parts[1][:5] if len(parts) > 1 and parts[1] else None
    if not _DAY.match(day) or (hour is not None and not _TIME.match(hour)) or len(parts) > 2:
        raise TodoError("`due` must be YYYY-MM-DD or YYYY-MM-DD HH:MM")
    try:
        datetime.strptime(day, "%Y-%m-%d")
    except ValueError as error:
        raise TodoError("`due` is not a real day") from error
    return day, hour


def due_at(day: str | None, hour: str | None, zone: str | None) -> float | None:
    """The moment to remind at (unix seconds), only for an item with a time."""
    if not day or not hour:
        return None
    try:
        moment = datetime.strptime(f"{day} {hour}", "%Y-%m-%d %H:%M")
        if zone:
            from zoneinfo import ZoneInfo

            return moment.replace(tzinfo=ZoneInfo(zone)).timestamp()
        return moment.timestamp()  # the server's own time zone
    except Exception:  # noqa: BLE001
        return None


def shown(item: dict[str, Any]) -> dict[str, Any]:
    """An item as the apps and the agent read it."""
    out = {"id": item["id"], "text": item["text"], "done": bool(item.get("done"))}
    if item.get("day"):
        out["due"] = item["day"] + (" " + item["time"] if item.get("time") else "")
    if item.get("by"):
        out["by"] = item["by"]
    return out


def _update(folder: Path | None, change):
    from .store import Store

    return Store(_folder(folder))._update(FILE, KEY, change)


def _prune(table: dict[str, Any], now: float) -> None:
    for key in [k for k, v in table.items() if not isinstance(v, dict) or (v.get("done") and now - float(v.get("done_at") or 0) > KEEP_DONE_S)]:
        table.pop(key, None)


def _order(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    # open first; then by day (none last), time, and when it was added
    return sorted(items, key=lambda i: (bool(i.get("done")), i.get("day") or "9999-99-99", i.get("time") or "99:99", i.get("created") or 0))


def items(folder: Path | None = None, *, now: float | None = None) -> list[dict[str, Any]]:
    stamp = time.time() if now is None else now

    def read(table: dict[str, Any]) -> list[dict[str, Any]]:
        _prune(table, stamp)
        return [dict(v) for v in table.values() if isinstance(v, dict) and v.get("id") != "_meta"]

    return [shown(i) for i in _order(_update(folder, read))]


def add(text: Any, due: Any = None, zone: Any = None, by: str = "app", folder: Path | None = None, now: float | None = None) -> dict[str, Any]:
    clean = _clean_text(text)
    day, hour = parse_due(due)
    stamp = time.time() if now is None else now
    zone_name = _zone(zone)

    def change(table: dict[str, Any]) -> dict[str, Any]:
        _prune(table, stamp)
        meta = table.setdefault("_meta", {"id": "_meta"})
        if zone_name:
            meta["zone"] = zone_name
        if sum(1 for v in table.values() if isinstance(v, dict) and v.get("id") != "_meta" and not v.get("done")) >= MAX_OPEN:
            raise TodoError("the list is full", 409)
        ident = uuid.uuid4().hex[:12]
        z = zone_name or meta.get("zone")
        item = {"id": ident, "text": clean, "done": False, "created": stamp, "by": by[:40],
                "day": day, "time": hour, "zone": z, "at": due_at(day, hour, z), "reminded": False}
        table[ident] = item
        return shown(item)

    return _update(folder, change)


def change(ident: Any, *, done: Any = None, text: Any = None, due: Any = "keep", zone: Any = None,
           folder: Path | None = None, now: float | None = None) -> dict[str, Any]:
    if not isinstance(ident, str) or not _ID.match(ident):
        raise TodoError("no such item", 404)
    if done is not None and not isinstance(done, bool):
        raise TodoError("`done` must be true or false")
    clean = _clean_text(text) if text is not None else None
    new_due = parse_due(due) if due != "keep" else None
    stamp = time.time() if now is None else now
    zone_name = _zone(zone)

    def edit(table: dict[str, Any]) -> dict[str, Any]:
        item = table.get(ident)
        if not isinstance(item, dict):
            raise TodoError("no such item", 404)
        if clean is not None:
            item["text"] = clean
        if done is not None:
            item["done"] = done
            item["done_at"] = stamp if done else None
        if new_due is not None:
            item["day"], item["time"] = new_due
            if zone_name:
                item["zone"] = zone_name
            item["at"] = due_at(item["day"], item["time"], item.get("zone"))
            item["reminded"] = False  # a new time is reminded again
        return shown(item)

    return _update(folder, edit)


def remove(ident: Any, folder: Path | None = None) -> bool:
    if not isinstance(ident, str) or not _ID.match(ident):
        return False
    return bool(_update(folder, lambda table: table.pop(ident, None) is not None))


def claim_due(folder: Path | None = None, now: float | None = None) -> list[dict[str, Any]]:
    """The items whose time came, marked reminded under the lock: only one Hermes process sends each."""
    stamp = time.time() if now is None else now

    def take(table: dict[str, Any]) -> list[dict[str, Any]]:
        out = []
        for item in table.values():
            if not isinstance(item, dict) or item.get("id") == "_meta" or item.get("done") or item.get("reminded"):
                continue
            at = item.get("at")
            if isinstance(at, (int, float)) and at <= stamp:
                item["reminded"] = True
                if stamp - at <= LATE_S:
                    out.append(dict(item))
        return out

    return _update(folder, take)


def reminder_event(item: dict[str, Any], now: float | None = None) -> dict[str, Any]:
    from . import events

    return events.build(events.TODO, identifier=events.event_id("todo", item["id"], item.get("at")), title=item["text"], now=now)


# ------------------------------------------------------------ the reminder watch

_watch: threading.Thread | None = None
_watch_stop = threading.Event()  # the running thread's own: a new thread gets a new one


def _tick(enqueue) -> None:
    for item in claim_due():
        enqueue(reminder_event(item))


def start_watch(enqueue) -> None:
    """Every WATCH_S, sends the reminders whose time came. One thread per Hermes process; the lock keeps it to one push."""
    global _watch, _watch_stop
    if _watch is not None and _watch.is_alive():
        return
    stop = _watch_stop = threading.Event()

    def run() -> None:
        while not stop.wait(WATCH_S):
            try:
                _tick(enqueue)
            except Exception:  # noqa: BLE001 - the next tick tries again
                logger.debug("pluk_notify: the reminder watch failed once", exc_info=True)

    _watch = threading.Thread(target=run, name="pluk-notify-todos", daemon=True)
    _watch.start()


def stop_watch() -> None:
    global _watch
    _watch_stop.set()
    _watch = None  # a start that follows at once starts a new one, even while this one ends


# ------------------------------------------------------------ the agent's tool

DESCRIPTION = (
    "The user's own task list, the one PLUK Island shows on its Brief: add an item, tick it, untick it, remove it, or "
    "list them. Use it when the user asks to put something on their list or to-do (\"add milk to my list\", \"remind me "
    "to call Sam tomorrow at 9\"), or asks what is on it. An item with a day and a time is reminded at that time by a "
    "notification, without you. Pass the user's words, short. `due` is the day (YYYY-MM-DD) and, when they gave one, the "
    "time (YYYY-MM-DD HH:MM), in the user's own time; leave it out when they gave no day. To tick or remove, list first "
    "to find the item's id."
)

SCHEMA: dict[str, Any] = {
    "name": TOOL,
    "description": DESCRIPTION,
    "parameters": {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["add", "list", "done", "undo", "remove"]},
            "text": {"type": "string", "description": "The item, in the user's words (add)."},
            "due": {"type": "string", "description": "YYYY-MM-DD or YYYY-MM-DD HH:MM (add); none when no day was given."},
            "id": {"type": "string", "description": "The item's id, from list (done, undo, remove)."},
        },
        "required": ["action"],
    },
}


def handler(args: dict[str, Any], profile: str = "", **_: Any) -> str:
    try:
        args = args if isinstance(args, dict) else {}
        action = args.get("action")
        profile = str(profile or "").strip()[:30]
        if action == "add":
            item = add(args.get("text"), args.get("due"), by="agent" + (":" + profile if profile else ""))
            return json.dumps({"ok": True, "added": item})
        if action == "list":
            return json.dumps({"ok": True, "items": items()[:100]})
        if action in ("done", "undo"):
            return json.dumps({"ok": True, "item": change(args.get("id"), done=action == "done")})
        if action == "remove":
            return json.dumps({"ok": remove(args.get("id"))})
        return json.dumps({"ok": False, "error": "action must be add, list, done, undo or remove"})
    except TodoError as error:
        return json.dumps({"ok": False, "error": str(error)})


def register(ctx: Any) -> None:
    if not hasattr(ctx, "register_tool"):
        return
    try:
        mine = str(ctx.profile_name or "default")
    except Exception:  # noqa: BLE001
        mine = "default"

    def bound(args: Any = None, **_: Any) -> str:
        return handler(args, profile=mine)

    tool = {"name": TOOL, "toolset": "pluk", "schema": SCHEMA, "handler": bound}
    try:
        ctx.register_tool(**tool, description=DESCRIPTION, emoji="✅")
    except TypeError:  # a Hermes without the display fields
        ctx.register_tool(**tool)
