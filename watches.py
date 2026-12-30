"""Watches: scheduled jobs the user marked as such in the app (the idea comes from Redde, goosehouse-llc/redde; this code
is ours).

A watch looks for something now and then. When it finds nothing it answers "rien de neuf" (or "[SILENT]"), and nobody
is told (unasked.py). Here, after each of its runs: past SLOW_AFTER empty runs in a row, a watch that runs every N
minutes runs half as often (up to once a day); after PAUSE_AFTER, it pauses itself, with a reason the apps show. The
first run that finds something gives it back its own pace. A watch that finds something urgent starts its reply with
"URGENT:" and gets through the quiet hours. Only jobs marked as watches are ever changed, and only through Hermes' own
cron functions (cron/jobs.py, its lock).
"""

from __future__ import annotations

import logging
import re
import time
from pathlib import Path
from typing import Any, Callable, Optional

logger = logging.getLogger("hermes.plugins.pluk_notify")

FILE = "watches.json"
SLOW_AFTER = 5
PAUSE_AFTER = 14
MAX_EVERY_MIN = 24 * 60
PAUSE_REASON = "PLUK: nothing found 14 times in a row"
_CRON_SESSION = re.compile(r"^cron_([A-Za-z0-9]{4,64})_")


def job_of(session_id: Any) -> str:
    # by the session's name, or by the run Hermes says this is (cron_runs.py: Hermes 1.0 names a run like a local chat)
    from . import cron_runs

    return cron_runs.job_of(session_id)


def note_run(folder: Path, profile: str, job_id: str, found: bool, every: Optional[int], now: Optional[float] = None) -> dict[str, Any]:
    """Counts one run of a watch; what to do now: {"action": none|slow|pause|restore, "every": minutes}.
    [every]: the job's interval in minutes (None when it runs on a clock schedule, which is never slowed)."""
    from .store import _exclusive, _read_json, _write_json

    stamp = time.time() if now is None else now
    key = f"{profile}/{job_id}"
    with _exclusive(folder):
        table = _read_json(folder / FILE)
        table = table if isinstance(table, dict) else {}
        row = table.get(key) if isinstance(table.get(key), dict) else {}
        action: dict[str, Any] = {"action": "none"}
        if found:
            if row.get("base") and every and every != row["base"]:
                action = {"action": "restore", "every": int(row["base"])}
            row = {"empty": 0, "at": stamp}
        else:
            empty = int(row.get("empty") or 0) + 1
            row = {**row, "empty": empty, "at": stamp}
            if empty >= PAUSE_AFTER:
                action = {"action": "pause"}
                row["empty"] = 0
            elif empty >= SLOW_AFTER and every and every < MAX_EVERY_MIN:
                row.setdefault("base", every)
                action = {"action": "slow", "every": min(every * 2, MAX_EVERY_MIN)}
        table[key] = row
        # a row not heard of in 60 days goes
        table = {k: v for k, v in table.items() if isinstance(v, dict) and stamp - float(v.get("at") or 0) < 60 * 86400}
        _write_json(folder / FILE, table)
    return action


def _hermes_jobs() -> Any:
    from cron import jobs

    return jobs


def after_run(session_id: Any, found: bool, profile: str, watched: set[str], folder: Path,
              jobs_module: Optional[Callable[[], Any]] = None) -> str:
    """After a scheduled run of [session_id]: counts it when its job is a watch, and slows, pauses or restores the job.
    The action taken ("" when none)."""
    job_id = job_of(session_id)
    if not job_id or job_id not in watched:
        return ""
    jobs = (jobs_module or _hermes_jobs)()
    job = jobs.get_job(job_id)
    if not job:
        return ""
    schedule = job.get("schedule") if isinstance(job.get("schedule"), dict) else {}
    every = schedule.get("minutes") if schedule.get("kind") == "interval" and isinstance(schedule.get("minutes"), int) else None
    action = note_run(folder, profile, job_id, found, every)
    if action["action"] in ("slow", "restore"):
        jobs.update_job(job_id, {"schedule": f"every {action['every']}m"})
    elif action["action"] == "pause":
        jobs.pause_job(job_id, PAUSE_REASON)
    return action["action"] if action["action"] != "none" else ""
