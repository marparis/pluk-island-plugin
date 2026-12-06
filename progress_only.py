"""A turn that ends with a routine progress update while the work goes on sends no "reply ready" push.

After Hermes Conduit's ``explicit_progress.py`` and its ``progress_only`` flag (plugin 0.231; MIT, (c) 2026 Hermes
Conduit contributors, see LICENSE-CONDUIT): the agent says so itself, by calling ``pluk_progress_only`` as the last tool
of its turn. Nothing is guessed from the words. Any later tool call in the same turn takes it back, a new turn starts
with notifications on, and anything unknown (no session, no turn, a failed call) lets the push through. The reply stays
in the chat; approvals, questions and failures are never quieted by it.
"""

from __future__ import annotations

import json
import threading
from collections import OrderedDict
from typing import Any

TOOL = "pluk_progress_only"
SCHEMA: dict[str, Any] = {
    "name": TOOL,
    "description": (
        "Only when this turn ends with a routine progress update while the work will continue (a step of a longer job, "
        "a loop's check that found nothing new): call this as your last tool action, and the user's phone gets no "
        "\"reply ready\" notification for this turn. The reply stays in the chat. Any further tool work takes it back. "
        "Never for a finished or substantive answer, a question, an approval request or anything the user must do; "
        "when unsure, do not call it and let the reply notify. Normal replies notify without any tool."
    ),
    "parameters": {"type": "object", "properties": {}},
}


def handler(args: Any = None, **_: Any) -> str:
    return json.dumps({"ok": True, "progress_requested": True})


def _known(value: Any) -> bool:
    return isinstance(value, str) and bool(value)


class ProgressOnly:
    """Per session: the turn whose last tool asked for no ready push."""

    def __init__(self, limit: int = 512) -> None:
        self._lock = threading.Lock()
        self._limit = limit
        self._marked: OrderedDict[str, str] = OrderedDict()

    def tool_started(self, session: Any, tool: Any) -> None:
        """Any tool after the request takes it back (the request itself is marked when its result comes)."""
        if not _known(session):
            return
        if tool != TOOL:
            with self._lock:
                self._marked.pop(session, None)

    def tool_done(self, session: Any, turn: Any, tool: Any, result: Any) -> bool:
        if tool != TOOL or not _known(session) or not _known(turn):
            return False
        try:
            value = json.loads(result) if isinstance(result, str) and len(result) <= 10_000 else result
        except (ValueError, TypeError):
            value = None
        if not (isinstance(value, dict) and value.get("ok") is True and value.get("progress_requested") is True):
            return False
        with self._lock:
            self._marked.pop(session, None)
            self._marked[session] = turn
            while len(self._marked) > self._limit:
                self._marked.popitem(last=False)
        return True

    def quiet(self, session: Any, turn: Any) -> bool:
        if not _known(session) or not _known(turn):
            return False
        with self._lock:
            return self._marked.get(session) == turn

    def ended(self, session: Any) -> None:
        if _known(session):
            with self._lock:
                self._marked.pop(session, None)

    def clear(self) -> None:
        with self._lock:
            self._marked.clear()
