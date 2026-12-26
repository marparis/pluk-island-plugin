"""The user's Google Calendar, read on the server for PLUK Cockpit's Brief (the phone reads its own calendar).

It uses the connection the user already made in Hermes' google-workspace skill (google_token.json in the Hermes home):
nothing to set up here, no key of ours. When the skill or its connection is missing, the answer says so and the Brief
shows how to connect it from a chat. Only what the Brief shows comes back: title, start, end, place; never the
description, the guests or the links. Kept a few minutes, so a Brief opened twice asks Google once.
"""

from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

KEEP_S = 300
TIMEOUT_S = 25
MAX_EVENTS = 40
_cache: dict[tuple[str, str], tuple[float, dict[str, Any]]] = {}
_lock = threading.Lock()


def _home() -> Path:
    from .store import hermes_root

    return hermes_root()


def _script(home: Path) -> Path | None:
    """The skill's google_api.py: the user's own copy first, then the one shipped with Hermes."""
    candidates = sorted(home.glob("skills/**/google-workspace/scripts/google_api.py"))
    try:
        import hermes_constants  # noqa: F401 - only to find Hermes' own folder

        source = Path(sys.modules["hermes_constants"].__file__).resolve().parent
        candidates.append(source / "skills" / "productivity" / "google-workspace" / "scripts" / "google_api.py")
    except Exception:  # noqa: BLE001
        pass
    return next((c for c in candidates if c.is_file()), None)


def _clip(value: Any, maximum: int) -> str:
    return " ".join(str(value or "").split())[:maximum]


def shown(rows: Any) -> list[dict[str, str]]:
    out = []
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict) or row.get("status") == "cancelled":
            continue
        start = _clip(row.get("start"), 40)
        if not start:
            continue
        out.append({"title": _clip(row.get("summary"), 160) or "(no title)", "start": start, "end": _clip(row.get("end"), 40),
                    "place": _clip(row.get("location"), 160)})
    return out[:MAX_EVENTS]


def read(start: str, end: str, *, runner=subprocess.run, now: float | None = None) -> dict[str, Any]:
    """{"connected": bool, "events": [...]} between [start] and [end] (ISO times with their zone)."""
    stamp = time.time() if now is None else now
    key = (start, end)
    with _lock:
        kept = _cache.get(key)
        if kept and stamp - kept[0] < KEEP_S:
            return kept[1]
    home = _home()
    script = _script(home)
    if script is None or not (home / "google_token.json").is_file():
        answer: dict[str, Any] = {"connected": False, "events": []}
    else:
        done = runner([sys.executable, str(script), "calendar", "list", "--start", start, "--end", end, "--max", str(MAX_EVENTS)],
                      capture_output=True, text=True, timeout=TIMEOUT_S, cwd=str(script.parent),
                      env={**__import__("os").environ, "HERMES_HOME": str(home)})
        if done.returncode != 0:
            answer = {"connected": True, "events": [], "failed": True}
        else:
            try:
                answer = {"connected": True, "events": shown(json.loads(done.stdout or "[]"))}
            except ValueError:
                answer = {"connected": True, "events": [], "failed": True}
    if not answer.get("failed"):
        with _lock:
            _cache[key] = (stamp, answer)
            while len(_cache) > 16:
                _cache.pop(next(iter(_cache)))
    note_health(answer, stamp)
    return answer


# How the reads went, for Pulse's "lost sight of your calendar" (pulse/pulse_access.py, after hermes-conduit-notifier
# 0.293.0): when the last one worked, and how the latest went. Written when that changes, or once an hour at most.
HEALTH_FILE = "calendar_health.json"
HEALTH_REFRESH_S = 3600


def note_health(answer: dict[str, Any], now: float) -> None:
    state = "failed" if answer.get("failed") else ("ok" if answer.get("connected") else "disconnected")
    try:
        from .store import _exclusive, _read_json, _write_json, data_dir

        folder = data_dir()
        kept = _read_json(folder / HEALTH_FILE)
        kept = kept if isinstance(kept, dict) else {}
        if kept.get("last") == state and (state != "ok" or now - float(kept.get("ok_at") or 0) < HEALTH_REFRESH_S):
            return
        with _exclusive(folder / ".calendar_health_lock"):  # its own lock: a read may happen under the store's
            kept = _read_json(folder / HEALTH_FILE)
            kept = kept if isinstance(kept, dict) else {}
            kept.update(last=state, last_at=now)
            if state == "ok":
                kept["ok_at"] = now
            _write_json(folder / HEALTH_FILE, kept)
    except Exception:  # noqa: BLE001 - a read never fails for this
        pass


def health() -> dict[str, Any]:
    """{"last": "ok" | "failed" | "disconnected", "last_at", "ok_at"?}, or {} before any read."""
    try:
        from .store import _read_json, data_dir

        kept = _read_json(data_dir() / HEALTH_FILE)
    except Exception:  # noqa: BLE001
        return {}
    return kept if isinstance(kept, dict) else {}
