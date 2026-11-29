"""How fast each reply was written, in tokens per second, for the apps' « reply speed » (shown beside the message box
when the user turns it on).

Taken from Hermes Conduit's notifier plugin (kaishi00/hermes-conduit-notifier reply_speed.py, MIT, (c) 2026 Hermes
Conduit contributors; see LICENSE-CONDUIT), shortened: only each turn's own speed is kept, not the link to the stored
reply. Hermes' ``post_api_request`` hook reports every model call of a turn with the provider's token counts and its
times; each turn adds up its calls here. A call is timed from its first streamed chunk to its end, the model writing;
a call with no streamed chunk, or one whose provider reports reasoning tokens (hidden thinking can come before the
first chunk), is timed from the request instead, so a speed can read low but never higher than the model wrote.

State lives in the profile's ``pluk-reply-speeds.db``, the newest MAX_TURNS turns of every chat together, the oldest
dropped first (a few MB at most). Failing here only leaves a reply without a speed.
"""

from __future__ import annotations

import math
import os
import sqlite3
import threading
from contextlib import closing
from pathlib import Path
from typing import Any, Dict, List, Optional

FILE_NAME = "pluk-reply-speeds.db"
MAX_TURNS = 20000
MAX_ID_LENGTH = 200
# Shorter than this a call's writing time is noise (a cached or empty answer).
MIN_SECONDS = 0.05
_lock = threading.Lock()


def _number(value: Any) -> Optional[float]:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) else None


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) and 0 < len(value.strip()) <= MAX_ID_LENGTH else ""


def call_measure(started_at: Any, ended_at: Any, first_chunk_at: Any, usage: Any) -> Optional[tuple]:
    """(output tokens, seconds writing) for one model call, or None when it can't give a speed."""
    if not isinstance(usage, dict):
        return None
    tokens = _number(usage.get("output_tokens"))
    started, ended, first = _number(started_at), _number(ended_at), _number(first_chunk_at)
    if tokens is None or tokens < 1 or started is None or ended is None or ended <= started:
        return None
    reasoning = _number(usage.get("reasoning_tokens")) or 0
    begin = first if first is not None and started <= first < ended and reasoning <= 0 else started
    seconds = ended - begin
    if seconds < MIN_SECONDS:
        seconds = ended - started
    if seconds < MIN_SECONDS:
        return None
    return int(tokens), seconds


def speed(turn: Dict[str, Any]) -> Optional[float]:
    seconds = _number(turn.get("seconds"))
    tokens = _number(turn.get("output_tokens"))
    if not seconds or seconds < MIN_SECONDS or not tokens:
        return None
    return round(tokens / seconds, 1)


class ReplySpeedStore:
    def __init__(self, home: Any) -> None:
        self.path = Path(home) / FILE_NAME

    def add_call(self, session_id: Any, turn_id: Any, started_at: Any, ended_at: Any,
                 first_chunk_at: Any = None, usage: Any = None) -> bool:
        """Adds one model call to its turn; whether it counted."""
        session, turn = _text(session_id), _text(turn_id)
        measured = call_measure(started_at, ended_at, first_chunk_at, usage)
        if not session or not turn or measured is None:
            return False
        tokens, seconds = measured
        with _lock, closing(self._open()) as db, db:
            db.execute(
                "INSERT INTO turns (session_id, turn_id, started_at, ended_at, output_tokens, seconds, calls) "
                "VALUES (?, ?, ?, ?, ?, ?, 1) ON CONFLICT (session_id, turn_id) DO UPDATE SET "
                "started_at = MIN(started_at, excluded.started_at), ended_at = MAX(ended_at, excluded.ended_at), "
                "output_tokens = output_tokens + excluded.output_tokens, seconds = seconds + excluded.seconds, "
                "calls = calls + 1",
                (session, turn, float(started_at), float(ended_at), tokens, seconds))
            db.execute("DELETE FROM turns WHERE rowid IN (SELECT rowid FROM turns ORDER BY ended_at DESC "
                       "LIMIT -1 OFFSET ?)", (MAX_TURNS,))
        return True

    def recent(self, session_id: Any, limit: int = 20) -> List[Dict[str, Any]]:
        """The newest turns of a chat, newest first, each with its speed."""
        session = _text(session_id)
        if not session or not self.path.exists():
            return []
        try:
            with closing(sqlite3.connect(f"{self.path.resolve().as_uri()}?mode=ro", uri=True, timeout=5)) as db:
                rows = db.execute("SELECT ended_at, output_tokens, seconds, calls FROM turns WHERE session_id = ? "
                                  "ORDER BY ended_at DESC LIMIT ?", (session, max(1, min(int(limit), 100)))).fetchall()
        except sqlite3.Error:
            return []
        out = []
        for ended, tokens, seconds, calls in rows:
            rate = speed({"output_tokens": tokens, "seconds": seconds})
            if rate:
                out.append({"ended_at": ended, "output_tokens": tokens, "tokens_per_s": rate, "calls": calls})
        return out

    def _open(self) -> sqlite3.Connection:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if not self.path.exists():
            os.close(os.open(self.path, os.O_WRONLY | os.O_CREAT, 0o600))
        db = sqlite3.connect(self.path, timeout=5)
        db.execute("CREATE TABLE IF NOT EXISTS turns (session_id TEXT NOT NULL, turn_id TEXT NOT NULL, "
                   "started_at REAL NOT NULL, ended_at REAL NOT NULL, output_tokens INTEGER NOT NULL, "
                   "seconds REAL NOT NULL, calls INTEGER NOT NULL, PRIMARY KEY (session_id, turn_id))")
        db.execute("CREATE INDEX IF NOT EXISTS turns_by_session ON turns (session_id, ended_at)")
        db.execute("CREATE INDEX IF NOT EXISTS turns_by_end ON turns (ended_at)")
        return db
