"""Where a reply's chat lives, and the chat it continues after a compression: for clearer notifications.

After Hermes Conduit's ``push_place.py`` and ``events.chat_root`` (MIT, (c) 2026 Hermes Conduit contributors; see
LICENSE-CONDUIT):

- ``place``: the scheduled job a run belongs to, else the project the chat's folder is in (a project made in Hermes, else
  its git repository's name); the phone shows it with the chat's title ("Daily digest", "pluk-island · Fix the login").
- ``chat_root``: the chat's first session when Hermes' compression moved it on to another; the phone keeps one
  notification per chat by it, so a reply after a compression replaces the one before instead of adding a second.

Read-only, from the profile's ``state.db`` (opened read-only) and Hermes' own readers. Every lookup fails to "": a push
never waits on, or fails for, its place.
"""

from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
from pathlib import Path
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)

MAX_CHARS = 60
MAX_HOPS = 32
_CRON_SESSION = re.compile(r"^cron_([A-Za-z0-9]{4,64})_")


def _home() -> Optional[Path]:
    try:
        from hermes_constants import get_hermes_home

        return Path(get_hermes_home())
    except Exception:  # noqa: BLE001
        return None


def _rows(home: Path) -> Optional[sqlite3.Connection]:
    path = Path(home) / "state.db"
    if not path.is_file():
        return None
    db = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=1.0)
    db.row_factory = sqlite3.Row
    return db


def _row(db: sqlite3.Connection, session_id: str) -> Optional[dict]:
    row = db.execute("SELECT * FROM sessions WHERE id = ?", (session_id,)).fetchone()
    return dict(row) if row else None


def _continues(child: dict, parent: dict) -> bool:
    """Whether [child] is [parent]'s compression continuation (not a branch, a reset, a subagent's or a tool's run)."""
    if parent.get("end_reason") != "compression" or (child.get("source") or "") == "tool":
        return False
    try:
        config = json.loads(child.get("model_config") or "{}")
    except (TypeError, ValueError):
        config = {}
    config = config if isinstance(config, dict) else {}
    if parent.get("id") in (config.get("_branched_from"), config.get("_reset_from"), config.get("_delegate_from")):
        return False
    return (child.get("started_at") or 0) >= (parent.get("ended_at") or 0)


def chat_root(session_id: Any, home: Optional[Path] = None) -> str:
    """The first session of the chat [session_id] continues through compression; "" when it continues none."""
    if not isinstance(session_id, str) or not session_id:
        return ""
    home = home or _home()
    if home is None:
        return ""
    try:
        db = _rows(home)
    except sqlite3.Error:
        return ""
    if db is None:
        return ""
    try:
        seen = [session_id]
        child = _row(db, session_id)
        for _ in range(MAX_HOPS):
            parent_id = child and child.get("parent_session_id")
            if not parent_id or parent_id in seen:
                break
            parent = _row(db, parent_id)
            if parent is None or not _continues(child, parent):
                break
            seen.append(parent_id)
            child = parent
        return seen[-1] if len(seen) > 1 else ""
    except sqlite3.Error:
        return ""
    finally:
        db.close()


def job_name(session_id: str, reader: Optional[Callable[[str], Any]] = None) -> str:
    """The name of the scheduled job whose run this session is (Hermes names a run's session cron_<job>_<when>)."""
    from . import cron_runs

    job_id = cron_runs.job_of(session_id)  # by its name, or by the run Hermes says this is (Hermes 1.0)
    if not job_id:
        return ""
    try:
        if reader is None:
            from cron.jobs import get_job as reader
        record = reader(job_id)
    except Exception:  # noqa: BLE001 - an older Hermes, or a job deleted meanwhile
        return ""
    name = record.get("name") if isinstance(record, dict) else None
    return name if isinstance(name, str) else ""


def project_name(session_id: str, home: Optional[Path] = None) -> str:
    """The project the chat's folder belongs to: one made in Hermes that holds it, else its git repository's name."""
    home = home or _home()
    if home is None:
        return ""
    try:
        db = _rows(home)
        if db is None:
            return ""
        try:
            row = _row(db, session_id) or {}
        finally:
            db.close()
    except sqlite3.Error:
        return ""
    cwd, repo = _text(row.get("cwd")), _text(row.get("git_repo_root"))
    for folder in (cwd, repo):
        if folder:
            named = _made_project(Path(home), folder)
            if named:
                return named
    return os.path.basename(repo.rstrip("/\\")) if repo else ""


def _made_project(home: Path, folder: str) -> str:
    path = home / "projects.db"
    if not path.is_file():
        return ""
    try:
        from hermes_cli import projects_db

        with projects_db.connect_closing(path) as conn:
            project = projects_db.project_for_path(conn, folder)
    except Exception:  # noqa: BLE001 - an older Hermes, or a store mid-migration
        return ""
    name = getattr(project, "name", "") if project is not None else ""
    return name if isinstance(name, str) else ""


def place(session_id: Any) -> str:
    """The place of a push about [session_id]'s turn: its scheduled job's name, else its project's; "" when none."""
    if not isinstance(session_id, str) or not session_id:
        return ""
    try:
        return _clean(job_name(session_id) or project_name(session_id))
    except Exception:  # noqa: BLE001 - a push never fails on its place
        logger.debug("pluk_notify: no place for a push", exc_info=True)
        return ""


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _clean(value: Any) -> str:
    text = " ".join(value.split()) if isinstance(value, str) else ""
    return text if len(text) <= MAX_CHARS else text[: MAX_CHARS - 1].rstrip() + "\u2026"
