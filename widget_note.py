"""A few lines the agent writes on the user's home screen (the idea comes from Redde, goosehouse-llc/redde).

The agent's pluk_widget tool sets one note per agent: a short title and up to four short lines, shown from now until a
time it gives (the end of a meeting, tonight), or clears it. The note goes to the phones as a quiet push (it never
wakes a sleeping phone, never shows a notification); the phone's "Agent's note" widget draws it, and leaves it out
once its time is over. Nothing runs on the phone for it, and nothing here runs unless the agent calls the tool.
"""

from __future__ import annotations

import json
import logging
import re
import time
from datetime import datetime
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)

TOOL = "pluk_widget"
MAX_LINES = 4
LINE_CHARS = 80
TITLE_CHARS = 40
MAX_HOURS = 24
_TIME = re.compile(r"^\d{2}:\d{2}$")
_WHEN = re.compile(r"^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}$")


class NoteError(ValueError):
    pass


def _line(value: Any, maximum: int) -> str:
    return " ".join(str(value or "").split())[:maximum] if isinstance(value, str) else ""


def until_of(value: Any, now: float) -> int:
    """When the note ends (unix seconds): "HH:MM" (today, or tomorrow when it is past), "YYYY-MM-DD HH:MM", or a
    number of hours; within a day. None or "" ends it in 4 hours."""
    if value is None or value == "":
        return int(now + 4 * 3600)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        hours = float(value)
        if not 0 < hours <= MAX_HOURS:
            raise NoteError(f"`until` in hours must be between 0 and {MAX_HOURS}")
        return int(now + hours * 3600)
    if not isinstance(value, str):
        raise NoteError("`until` must be HH:MM, YYYY-MM-DD HH:MM or a number of hours")
    text = value.strip()
    try:
        if _TIME.match(text):
            today = datetime.fromtimestamp(now)
            moment = today.replace(hour=int(text[:2]), minute=int(text[3:]), second=0, microsecond=0)
            stamp = moment.timestamp()
            if stamp <= now:
                stamp += 86400
        elif _WHEN.match(text):
            stamp = datetime.strptime(text.replace("T", " "), "%Y-%m-%d %H:%M").timestamp()
        else:
            raise ValueError
    except ValueError:
        raise NoteError("`until` must be HH:MM, YYYY-MM-DD HH:MM or a number of hours") from None
    if not now < stamp <= now + MAX_HOURS * 3600:
        raise NoteError(f"`until` must be within the next {MAX_HOURS} hours")
    return int(stamp)


def note_event(profile: str, title: Any, lines: Any, until: Any, now: Optional[float] = None) -> dict[str, Any]:
    """The push that sets the note; raises NoteError on anything the phone would not show."""
    from . import events

    stamp = time.time() if now is None else now
    shown = [_line(x, LINE_CHARS) for x in (lines if isinstance(lines, list) else [])]
    shown = [x for x in shown if x][:MAX_LINES]
    head = _line(title, TITLE_CHARS)
    if not head and not shown:
        raise NoteError("a note needs a title or a line")
    return events.build(events.WIDGET, identifier=events.event_id("widget", profile, stamp), profile=profile, title=head,
                        lines=shown, until=until_of(until, stamp), now=stamp)


def clear_event(profile: str, now: Optional[float] = None) -> dict[str, Any]:
    from . import events

    stamp = time.time() if now is None else now
    return events.build(events.WIDGET, identifier=events.event_id("widget", profile, stamp, "clear"), profile=profile, now=stamp)


DESCRIPTION = (
    "Writes a short note on the user's phone home screen (PLUK Island's \"Agent's note\" widget), from now until a time "
    "you give: a title and up to four short lines, such as the next meeting's room and who comes, or tonight's plan. "
    "It makes no sound and shows no notification; it leaves the screen by itself at `until`. Use it only when the user "
    "asked for it, or when a short note on their screen clearly helps for the next hours. `clear` takes your note off."
)

SCHEMA: dict[str, Any] = {
    "name": TOOL,
    "description": DESCRIPTION,
    "parameters": {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["set", "clear"]},
            "title": {"type": "string", "description": "A few words (set)."},
            "lines": {"type": "array", "items": {"type": "string"}, "description": "Up to four short lines (set)."},
            "until": {"type": "string", "description": "When it leaves the screen: HH:MM, YYYY-MM-DD HH:MM, in the user's time; within 24 hours (set). Default: 4 hours."},
        },
        "required": ["action"],
    },
}


def handler(args: Any, profile: str, enqueue: Callable[[dict[str, Any]], Any], now: Optional[float] = None) -> str:
    try:
        args = args if isinstance(args, dict) else {}
        action = args.get("action")
        if action == "set":
            enqueue(note_event(profile, args.get("title"), args.get("lines"), args.get("until"), now))
            return json.dumps({"ok": True})
        if action == "clear":
            enqueue(clear_event(profile, now))
            return json.dumps({"ok": True})
        return json.dumps({"ok": False, "error": "action must be set or clear"})
    except NoteError as error:
        return json.dumps({"ok": False, "error": str(error)})


def register(ctx: Any, enqueue: Callable[[dict[str, Any]], Any]) -> None:
    if not hasattr(ctx, "register_tool"):
        return
    try:
        mine = str(ctx.profile_name or "default")
    except Exception:  # noqa: BLE001
        mine = "default"

    def bound(args: Any = None, **_: Any) -> str:
        return handler(args, mine, enqueue)

    tool = {"name": TOOL, "toolset": "pluk", "schema": SCHEMA, "handler": bound}
    try:
        ctx.register_tool(**tool, description=DESCRIPTION, emoji="\U0001F4CC")
    except TypeError:  # a Hermes without the display fields
        ctx.register_tool(**tool)
