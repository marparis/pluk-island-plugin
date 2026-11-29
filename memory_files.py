"""The agent's own memory, readable and editable from the apps: MEMORY.md (what it learned) and USER.md (what it knows
of the user), one entry at a time.

Hermes' Dashboard tells only their sizes and can only erase a whole file; the apps show each entry, and let the user
correct or forget one (an idea from n8n's Nod: « see, edit or forget each memory »; no Nod code is used). Every change
goes through Hermes' own memory store (tools/memory_tool_store.py MemoryStore): its file lock, its size limits and its
security scan of new text are the ones the agent itself obeys. Reads fall back to the plain files on an older Hermes;
changes then answer 501.
"""

from __future__ import annotations

import contextlib
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

TARGETS = ("memory", "user")
FILES = {"memory": "MEMORY.md", "user": "USER.md"}
DELIMITER = "\n§\n"
MAX_ENTRY = 4000  # one entry is a few lines; Hermes' own limits (2,200 and 1,375 characters by default) are tighter
MAX_ENTRIES = 400


class MemoryError_(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


@contextlib.contextmanager
def _scoped(home: Path) -> Iterator[None]:
    """Hermes' home of one profile for the duration: Hermes' memory module resolves its folder from it."""
    try:
        from hermes_constants import reset_hermes_home_override, set_hermes_home_override
    except Exception:  # noqa: BLE001 - an older Hermes
        yield
        return
    token = set_hermes_home_override(str(home))
    try:
        yield
    finally:
        reset_hermes_home_override(token)


def _store() -> Any:
    from tools.memory_tool import load_on_disk_store

    return load_on_disk_store()


def _plain(home: Path) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for target, name in FILES.items():
        path = home / "memories" / name
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            text = ""
        entries = [e.strip() for e in text.split(DELIMITER) if e.strip()][:MAX_ENTRIES]
        out[target] = {"entries": entries, "chars": len(DELIMITER.join(entries)), "limit": None, "enabled": True}
    return out


def read(home: Path) -> Dict[str, Any]:
    """Both files of a profile: {memory: {entries, chars, limit, enabled}, user: {...}, editable}."""
    try:
        with _scoped(home):
            store = _store()
            out: Dict[str, Any] = {}
            for target in TARGETS:
                entries = list(store.user_entries if target == "user" else store.memory_entries)[:MAX_ENTRIES]
                out[target] = {
                    "entries": entries,
                    "chars": len(DELIMITER.join(entries)),
                    "limit": store.user_char_limit if target == "user" else store.memory_char_limit,
                    "enabled": bool(store.target_enabled(target)),
                }
            out["editable"] = True
            return out
    except ImportError:
        out = _plain(home)
        out["editable"] = False
        return out


def _text(value: Any, what: str) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > MAX_ENTRY:
        raise MemoryError_(400, f"{what} must be text of 1 to {MAX_ENTRY} characters")
    return value.strip()


def change(home: Path, body: Dict[str, Any]) -> Dict[str, Any]:
    """{target, action: add|replace|remove, entry?, text?}. `entry` is the whole entry as read: only that exact one is
    changed (never another one that merely contains the same words). Returns Hermes' answer, or raises."""
    target = body.get("target")
    if target not in TARGETS:
        raise MemoryError_(400, "target is memory or user")
    action = body.get("action")
    try:
        with _scoped(home):
            store = _store()
            if action == "add":
                answer = store.add(target, _text(body.get("text"), "text"))
            elif action == "replace":
                entry = _text(body.get("entry"), "entry")
                answer = store.replace(target, entry, _text(body.get("text"), "text"), matched_entry=entry)
            elif action == "remove":
                entry = _text(body.get("entry"), "entry")
                answer = store.remove(target, entry, matched_entry=entry)
            else:
                raise MemoryError_(400, "action is add, replace or remove")
    except ImportError:
        raise MemoryError_(501, "This Hermes is too old to change its memory from the app") from None
    if not isinstance(answer, dict) or not answer.get("success"):
        message = answer.get("error") if isinstance(answer, dict) else None
        raise MemoryError_(400, str(message or "Hermes refused the change")[:400])
    return {"ok": True, **read(home)}


def entries_of(raw: str) -> List[str]:
    """The entries of one file's text (for tests and the plain fallback)."""
    return [e.strip() for e in (raw or "").split(DELIMITER) if e.strip()]


__all__ = ["read", "change", "entries_of", "MemoryError_", "TARGETS", "FILES", "DELIMITER", "Optional"]
