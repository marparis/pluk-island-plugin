"""A chat's Kanban cards: the tasks a chat handed to the board, on every board, for the line above the apps' composer
("Kanban · 2 of 10 running").

After Hermes Conduit's notifier (dashboard/api/chat_tasks.py, MIT, (c) 2026 kaishi00 and the Hermes Conduit
contributors; see LICENSE-CONDUIT), adapted to this plugin: the chat's sessions come from artifacts_index.lineage (the
chats it continues and those continuing it, since a compression changes the id).

Hermes stamps each task ``kanban_create`` makes with the session that made it (``tasks.session_id``), and a worker's
own cards inherit it, so a squad's fan-out counts as the chat's too. Every board is read (they are shared across
profiles), archived tasks and boards left out, each opened read-only: this never creates a board or runs Hermes'
migrations. A board whose tasks carry no ``session_id`` (an older Hermes) is skipped, and when none has it the answer
says ``supported: false`` so the apps show nothing rather than "no tasks". Read only when an app asks.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from . import artifacts_index

# The newest this many; a chat that made more than this is a board of its own.
LIMIT = 50
_COLUMNS = ("id", "title", "status", "assignee", "created_at", "started_at", "completed_at", "last_failure_error")


class ChatTasksError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def boards() -> List[Tuple[str, str, Path]]:
    """(slug, name, db path) for each board Hermes lists, archived ones left out; [] for a Hermes without boards."""
    try:
        from hermes_cli import kanban_db

        listed = kanban_db.list_boards(include_archived=False)
    except Exception:  # noqa: BLE001 - a Hermes without the board, or without boards
        return []
    found = []
    for meta in listed or []:
        slug = meta.get("slug") if isinstance(meta, dict) else None
        if not isinstance(slug, str) or not slug:
            continue
        name = meta.get("name") if isinstance(meta.get("name"), str) and meta.get("name") else slug
        try:
            path = meta.get("db_path") or kanban_db.kanban_db_path(board=slug)
        except Exception:  # noqa: BLE001 - a Hermes that lists boards but can't name their files
            continue
        found.append((slug, name, Path(path)))
    return found


def board_tasks(path: Path, ids: List[str]) -> Optional[List[Dict[str, Any]]]:
    """The board's tasks made by any of ``ids``; None when its tasks carry no session or it can't be opened."""
    if not path.exists():
        return []
    try:
        conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=2.0)
    except sqlite3.Error:
        return None
    try:
        conn.row_factory = sqlite3.Row
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(tasks)")}
        if "session_id" not in columns:
            return None
        wanted = [name for name in _COLUMNS if name in columns]
        marks = ", ".join("?" for _ in ids)
        rows = conn.execute(
            f"SELECT {', '.join(wanted)} FROM tasks WHERE session_id IN ({marks}) AND status IS NOT 'archived' "
            f"ORDER BY created_at DESC LIMIT {LIMIT}", tuple(ids)).fetchall()
        return [dict(row) for row in rows]
    except sqlite3.Error:
        return None
    finally:
        conn.close()


def _task(row: Dict[str, Any], slug: str, name: str) -> Dict[str, Any]:
    error = row.get("last_failure_error")
    return {
        "id": str(row["id"]),
        "title": str(row.get("title") or "")[:300],
        "status": str(row.get("status") or ""),
        "assignee": row.get("assignee") or None,
        "board": slug,
        "board_name": name,
        "created_at": row.get("created_at"),
        "started_at": row.get("started_at"),
        "completed_at": row.get("completed_at"),
        # only while it's still blocked by it
        "error": error[:500] if isinstance(error, str) and error.strip() and row.get("status") == "blocked" else None,
    }


def read(home: Any, session_id: Any, *, list_boards: Callable[[], List[Tuple[str, str, Path]]] = boards) -> Dict[str, Any]:
    sid = session_id.strip() if isinstance(session_id, str) else ""
    if not sid or len(sid) > 200:
        raise ChatTasksError(400, "session_id is required")
    try:
        conn = artifacts_index.open_db(home)
    except FileNotFoundError:
        raise ChatTasksError(404, "Session not found") from None
    try:
        ids = artifacts_index.lineage(conn, [sid])
    finally:
        conn.close()
    supported = False
    tasks: List[Dict[str, Any]] = []
    for slug, name, path in list_boards():
        rows = board_tasks(path, ids)
        if rows is None:
            continue
        supported = True
        tasks.extend(_task(row, slug, name) for row in rows)
    tasks.sort(key=lambda task: (task.get("created_at") or 0, task["id"]))
    return {"session_id": sid, "supported": supported, "tasks": tasks[-LIMIT:]}
