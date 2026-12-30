"""What to keep in mind: a few facts about the user that stay true ("in France I must take the insurance"), seen and
changed in the apps, read by the scheduled jobs that plan (the morning brief, a reminder of the day's events). The idea
comes from Redde (goosehouse-llc/redde); this code is ours.

One short list per host, in the plugin's folder, under the store's lock. A scheduled job's turn (its session is
"cron_<job>_…") gets the list as its context (turn_notes.pre_llm_call), never stored in the conversation. Other turns
do not: the agent's own memory is for those.
"""

from __future__ import annotations

import re
import time
import uuid
from pathlib import Path
from typing import Any, Optional

FILE = "keep_in_mind.json"
MAX_FACTS = 30
MAX_CHARS = 200
_ID = re.compile(r"^[0-9a-f]{12}$")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


class FactError(ValueError):
    pass


def _folder(folder: Optional[Path]) -> Path:
    if folder is not None:
        return Path(folder)
    from .store import data_dir

    return data_dir()


def facts(folder: Optional[Path] = None) -> list[dict[str, Any]]:
    from .store import _read_json

    value = _read_json(_folder(folder) / FILE)
    rows = value if isinstance(value, list) else []
    return [r for r in rows if isinstance(r, dict) and isinstance(r.get("id"), str) and isinstance(r.get("text"), str)][:MAX_FACTS]


def _change(folder: Optional[Path], change) -> list[dict[str, Any]]:
    from .store import _exclusive, _write_json

    where = _folder(folder)
    with _exclusive(where):
        rows = change(facts(where))
        _write_json(where / FILE, rows[:MAX_FACTS])
    return rows[:MAX_FACTS]


def add(text: Any, folder: Optional[Path] = None, now: Optional[float] = None) -> list[dict[str, Any]]:
    if not isinstance(text, str):
        raise FactError("a fact is a few words")
    clean = " ".join(_CONTROL.sub(" ", text).split())[:MAX_CHARS]
    if not clean:
        raise FactError("a fact is a few words")

    def change(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if any(r["text"].casefold() == clean.casefold() for r in rows):
            return rows
        if len(rows) >= MAX_FACTS:
            raise FactError(f"at most {MAX_FACTS} facts")
        return rows + [{"id": uuid.uuid4().hex[:12], "text": clean, "at": int(time.time() if now is None else now)}]

    return _change(folder, change)


def remove(fact_id: Any, folder: Optional[Path] = None) -> list[dict[str, Any]]:
    if not isinstance(fact_id, str) or not _ID.match(fact_id):
        raise FactError("a fact is named by its id")
    return _change(folder, lambda rows: [r for r in rows if r["id"] != fact_id])


def context_for(session_id: Any, folder: Optional[Path] = None) -> str:
    """The list as a scheduled job's turn reads it; "" for any other turn or an empty list."""
    from . import cron_runs

    if not cron_runs.is_run(session_id):  # by its name or by the run Hermes says this is (Hermes 1.0: local-<hex>)
        return ""
    rows = facts(folder)
    if not rows:
        return ""
    lines = "\n".join("- " + r["text"] for r in rows)
    return ("Things the user asked you to keep in mind (always true). When you plan, look at the days around each "
            "event for what they imply:\n" + lines)
