"""« Reçus »: what the scheduled jobs sent to the Inbox, kept by the plugin for every profile.

Hermes has its own Inbox (cron/inbox.py, `inbox.list`), but an app cannot rely on it: it answers for the profile of the
connection only, so one app never sees another bot's items, and on some hosts a run is noted "delivered" without the
mark that files it (seen on 2026-12-28: an empty Inbox while four jobs delivered there every morning). The plugin sees
every scheduled run end, in every profile's process (hooks.post_llm_call): it keeps the list itself.

One list per host, in the plugin's folder (received.json, under the store's lock, shared by every Hermes process). An
item is a run: its profile, its session, its job, when, the first words of the reply, read or not. A run that says
nothing ([SILENT], "rien de neuf") is not kept. The apps read it and mark it read (dashboard routes /received); the
answers have the shape of Hermes' `inbox.list` and `inbox.read`, so an app reads both the same way.
"""

from __future__ import annotations

import re
import time
from pathlib import Path
from typing import Any

FILE = "received.json"
KEY = "items"
# The runs that said nothing ([SILENT], "rien de neuf") of a job that files in « Reçus »: not shown there, but named,
# so the apps leave their sessions out of the Sessions list too (the user's word, 29/12: a scheduled task's run does
# not belong in Sessions, whether it had something to say or not).
QUIET = "quiet"
MAX_QUIET = 400
# What the apps ask for at most in one read (Hermes' own limit), and what is kept.
MAX_ITEMS = 200
MAX_PREVIEW = 600
# A script's output has no conversation to open: the app shows these words themselves.
MAX_TEXT = 4000
MAX_NAME = 120
# A run older than this leaves the list, read or not.
KEEP_S = 60 * 86400

_SESSION = re.compile(r"^[A-Za-z0-9_.:\-]{1,160}$")
_PROFILE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


class ReceivedError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def _folder(folder: Path | None) -> Path:
    if folder is not None:
        return Path(folder)
    from .store import data_dir

    return data_dir()


def _load(folder: Path) -> list[dict[str, Any]]:
    from .store import _read_json

    value = _read_json(folder / FILE)
    rows = value.get(KEY) if isinstance(value, dict) else None
    return [row for row in rows if isinstance(row, dict) and isinstance(row.get("session_id"), str)] if isinstance(rows, list) else []


def _quiet(folder: Path, now: float) -> list[dict[str, Any]]:
    from .store import _read_json

    value = _read_json(folder / FILE)
    rows = value.get(QUIET) if isinstance(value, dict) else None
    rows = rows if isinstance(rows, list) else []
    fresh = [row for row in rows if isinstance(row, dict) and isinstance(row.get("session_id"), str)
             and now - float(row.get("at") or 0) < KEEP_S]
    return fresh[-MAX_QUIET:]


def add_quiet(session_id: Any, *, folder: Path | None = None, now: float | None = None) -> bool:
    """Names a run that said nothing. False when it is not a session this list can hold."""
    from .store import _exclusive, _write_json

    if not isinstance(session_id, str) or not _SESSION.match(session_id):
        return False
    stamp = time.time() if now is None else now
    home = _folder(folder)
    with _exclusive(home):
        rows = [row for row in _quiet(home, stamp) if row["session_id"] != session_id]
        rows.append({"session_id": session_id, "at": stamp})
        _write_json(home / FILE, {KEY: _kept(_load(home), stamp), QUIET: rows[-MAX_QUIET:]})
    return True


def _kept(rows: list[dict[str, Any]], now: float) -> list[dict[str, Any]]:
    fresh = [row for row in rows if now - float(row.get("delivered_at") or 0) < KEEP_S]
    fresh.sort(key=lambda row: float(row.get("delivered_at") or 0), reverse=True)
    return fresh[:MAX_ITEMS]


def _words(value: Any, limit: int) -> str:
    return _CONTROL.sub(" ", value).strip()[:limit] if isinstance(value, str) else ""


def add(profile: Any, session_id: Any, job_id: Any, job_name: Any, preview: Any, *, folder: Path | None = None,
        now: float | None = None, script: bool = False) -> bool:
    """Files one run. The same session again (a job that answers twice) takes the newer words and is unread again.
    False when it is not a run this list can hold. [script]: a script-only job's output (cron_received.py): it has no
    conversation, so its words are kept longer, for the app to show."""
    from .store import _exclusive, _write_json

    if not isinstance(session_id, str) or not _SESSION.match(session_id):
        return False
    full = _words(preview, MAX_TEXT)
    words = full[:MAX_PREVIEW]
    if not words:
        return False
    stamp = time.time() if now is None else now
    home = _folder(folder)
    row = {
        "profile": profile if isinstance(profile, str) and _PROFILE.match(profile) else "default",
        "session_id": session_id,
        "job_id": _words(job_id, 64),
        "job_name": _words(job_name, MAX_NAME),
        "delivered_at": stamp,
        "preview": words,
        "unread": True,
    }
    if script:
        row["script"] = True
        row["text"] = full
    with _exclusive(home):
        rows = [old for old in _load(home) if old.get("session_id") != session_id]
        rows.append(row)
        # a run that answers after all is no longer a quiet one
        quiet = [q for q in _quiet(home, stamp) if q["session_id"] != session_id]
        _write_json(home / FILE, {KEY: _kept(rows, stamp), QUIET: quiet})
    return True


def listing(limit: Any = None, *, folder: Path | None = None, now: float | None = None) -> dict[str, Any]:
    """The newest first, as Hermes' `inbox.list` answers: {items, unread_count}."""
    size = limit if isinstance(limit, int) and not isinstance(limit, bool) and 1 <= limit <= MAX_ITEMS else MAX_ITEMS
    stamp = time.time() if now is None else now
    rows = _kept(_load(_folder(folder)), stamp)
    items = [{
        "profile": row.get("profile") or "default",
        "session_id": row["session_id"],
        "job_id": row.get("job_id") or "",
        "job_name": row.get("job_name") or "",
        "delivered_at": float(row.get("delivered_at") or 0),
        "preview": row.get("preview") or "",
        "unread": row.get("unread") is not False,
        "running": False,
        **({"script": True, "text": row.get("text") or row.get("preview") or ""} if row.get("script") is True else {}),
    } for row in rows[:size]]
    return {"items": items, "unread_count": sum(1 for row in rows if row.get("unread") is not False),
            "quiet": [row["session_id"] for row in _quiet(_folder(folder), stamp)]}


def set_read(session_id: Any, read: Any = True, *, folder: Path | None = None) -> dict[str, Any]:
    """Marks one run read or unread, as Hermes' `inbox.read` answers: {session_id, unread}."""
    from .store import _exclusive, _write_json

    if not isinstance(session_id, str) or not _SESSION.match(session_id):
        raise ReceivedError("`session_id` names a run")
    if not isinstance(read, bool):
        raise ReceivedError("`read` is true or false")
    home = _folder(folder)
    with _exclusive(home):
        rows = _load(home)
        found = next((row for row in rows if row.get("session_id") == session_id), None)
        if found is None:
            raise ReceivedError("no such run", 404)
        found["unread"] = not read
        _write_json(home / FILE, {KEY: rows, QUIET: _quiet(home, time.time())})
    return {"session_id": session_id, "unread": not read}


def remove(session_id: Any, *, folder: Path | None = None, now: float | None = None) -> dict[str, Any]:
    """Takes one run out of the list (0.15.6). It stays named among the quiet ones, so the apps do not put its
    session back in their Sessions list."""
    from .store import _exclusive, _write_json

    if not isinstance(session_id, str) or not _SESSION.match(session_id):
        raise ReceivedError("`session_id` names a run")
    stamp = time.time() if now is None else now
    home = _folder(folder)
    with _exclusive(home):
        rows = _load(home)
        left = [row for row in rows if row.get("session_id") != session_id]
        if len(left) == len(rows):
            raise ReceivedError("no such run", 404)
        quiet = [row for row in _quiet(home, stamp) if row["session_id"] != session_id]
        quiet.append({"session_id": session_id, "at": stamp})
        _write_json(home / FILE, {KEY: left, QUIET: quiet[-MAX_QUIET:]})
    return {"session_id": session_id, "removed": True}
