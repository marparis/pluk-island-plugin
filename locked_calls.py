"""A call started over the locked phone: whoever speaks is not proven to be the user, so nothing is done for them.

The phone leaves the note "locked" with each message of such a call (turn_notes.py). It used to be words only: the agent
was asked to wait for a permission, and a spoken "yes" was enough for it, whoever said it. Now the turn itself is held:
a tool that starts, changes, sends or deletes something is refused, and the agent tells the user to unlock the phone and
say it again. Answering, looking things up and writing a new document stay free, as the user asked.

What may run is a closed list: a tool nobody knows here is refused, never let through.
"""

from __future__ import annotations

import os
import re
from typing import Any

# The line an app adds to the message itself when the plugin could not take its note.
LINE = "(Appel lancé depuis le téléphone verrouillé"

MESSAGE = (
    "PLUK Island held this call: the user is speaking from a locked phone, so nobody proved who they are, and this would "
    "start, change, send or delete something. A spoken yes is not enough. Tell them in one short sentence to unlock the "
    "phone and say it again; once it is unlocked you can do it. Do not try another way. Answering, looking things up and "
    "writing a new document are fine."
)

READS = frozenset({
    "web_search", "web_extract", "web_fetch", "fetch", "browser_navigate", "browser_snapshot", "browser_get_text",
    "browser_get_images", "browser_vision", "browser_scroll", "browser_back", "read_file", "search_files", "list_files",
    "session_search", "skill_view", "skills_list", "vision_analyze", "image_generate", "text_to_speech", "todo", "clarify",
    "tool_search", "pluk_show",
})
READ_VERBS = frozenset({"get", "list", "search", "read", "find", "query", "show", "view", "status", "fetch", "lookup", "describe"})
ACT_VERBS = frozenset({
    "add", "approve", "archive", "buy", "call", "cancel", "clear", "close", "create", "delete", "disable", "edit", "enable",
    "execute", "forward", "insert", "install", "invite", "kill", "manage", "message", "move", "open", "order", "pay",
    "post", "publish", "remove", "rename", "replace", "reply", "reset", "restart", "run", "save", "schedule", "send", "set",
    "share", "start", "stop", "submit", "toggle", "trigger", "turn", "update", "upload", "write",
})
READ_ACTIONS = frozenset({"list", "get", "show", "view", "read", "search", "query", "status", "find", "recall"})
DOCUMENTS = frozenset({".md", ".txt", ".csv", ".html", ".docx", ".odt", ".pdf", ".rtf", ".xlsx", ".pptx"})
# Files Hermes or a person's tools obey: a "document" by its ending, an order by what it does.
OBEYED = re.compile(r"^(soul|agents|memory|user|skill|claude|gemini|hermes|heartbeat|tools|identity)\b", re.IGNORECASE)


def _new_document(args: Any) -> bool:
    path = next((args[k] for k in ("path", "file_path", "filename") if isinstance(args.get(k), str)), "") if isinstance(args, dict) else ""
    if not path.strip():
        return False
    parts = [p for p in re.split(r"[\\/]+", path.strip()) if p]
    if any(p.startswith(".") for p in parts) or any(p.lower() in ("skills", "memories", "plugins", "profiles") for p in parts):
        return False
    name = parts[-1]
    if os.path.splitext(name)[1].lower() not in DOCUMENTS or OBEYED.match(name):
        return False
    return not os.path.exists(os.path.expanduser(path.strip()))


def acts(tool_name: Any, args: Any = None) -> bool:
    """Whether this tool call would do something; an unknown tool does."""
    tool = tool_name.strip().lower() if isinstance(tool_name, str) else ""
    if tool in READS:
        return False
    if tool == "write_file":
        return not _new_document(args)
    action = args.get("action") if isinstance(args, dict) else None
    if isinstance(action, str) and action.strip():
        return action.strip().lower() not in READ_ACTIONS
    words = set(re.split(r"[^a-z0-9]+", tool))
    return not (words & READ_VERBS) or bool(words & ACT_VERBS)


def in_message(text: Any) -> bool:
    return isinstance(text, str) and LINE in text[-600:]
