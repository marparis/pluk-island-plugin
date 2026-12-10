"""What an agent sends of itself (a scheduled job's report, Pulse's news): quiet hours and a daily limit.

The idea comes from Redde (goosehouse-llc/redde); this code is ours. A reply the user did not ask for (Pulse's own
turn, a scheduled job's) is marked "unasked" by hooks.py. Here, at delivery: during the user's quiet hours, or past
their daily limit of such pushes, it still goes, but hushed: the phone shows it without sound or banner. A reply that
starts with "URGENT:" (a watch that found something that cannot wait) and anything that waits for the user (an
approval, a question, a call they allowed) always go as they are. Nothing runs here unless a push goes out.
"""

from __future__ import annotations

import re
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

FILE = "unasked.json"
LIMITS = (0, 3, 5, 10, 20)  # 0: no limit
DEFAULT_LIMIT = 10
URGENT = "urgent:"
# A scheduled watch with nothing to tell answers this, and nobody is told (as Hermes' own "[SILENT]").
NOTHING_NEW = ("rien de neuf", "nothing new")
_CLOCK = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
_ZONE = re.compile(r"^[A-Za-z][A-Za-z0-9_+\-/]{0,63}$")


def limit_of(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value in LIMITS else DEFAULT_LIMIT


def quiet_of(value: Any) -> list[str]:
    """["HH:MM", "HH:MM"] (from, to) or [] for none."""
    if isinstance(value, (list, tuple)) and len(value) == 2 and all(isinstance(v, str) and _CLOCK.match(v) for v in value) and value[0] != value[1]:
        return [value[0], value[1]]
    return []


def zone_of(value: Any) -> str:
    if not isinstance(value, str) or not _ZONE.match(value):
        return ""
    try:
        from zoneinfo import ZoneInfo

        ZoneInfo(value)
        return value
    except Exception:  # noqa: BLE001
        return ""


def _local(now: float, zone: str) -> datetime:
    if zone:
        try:
            from zoneinfo import ZoneInfo

            return datetime.fromtimestamp(now, ZoneInfo(zone))
        except Exception:  # noqa: BLE001
            pass
    return datetime.fromtimestamp(now)


def in_quiet(quiet: list[str], now: float, zone: str = "") -> bool:
    if not quiet:
        return False
    moment = _local(now, zone)
    minute = moment.hour * 60 + moment.minute
    start = int(quiet[0][:2]) * 60 + int(quiet[0][3:])
    end = int(quiet[1][:2]) * 60 + int(quiet[1][3:])
    return start <= minute < end if start < end else (minute >= start or minute < end)


def is_urgent(body: Any) -> bool:
    return isinstance(body, str) and body.lstrip().casefold().startswith(URGENT)


def is_nothing_new(text: Any) -> bool:
    """A scheduled watch's "nothing new": the whole reply, give or take its end mark."""
    return isinstance(text, str) and text.strip().rstrip(".!").strip().casefold() in NOTHING_NEW


def hushed(event: dict[str, Any], settings: dict[str, Any], folder: Path, now: Optional[float] = None) -> bool:
    """Whether [event] goes hushed. An unasked push is counted (once per day, under the store's lock)."""
    if not event.get("unasked") or event.get("urgent"):
        return False
    from .store import _exclusive, _read_json, _write_json

    stamp = time.time() if now is None else now
    zone = settings.get("zone") or ""
    day = _local(stamp, zone).strftime("%Y-%m-%d")
    with _exclusive(folder):
        kept = _read_json(folder / FILE)
        kept = kept if isinstance(kept, dict) and kept.get("day") == day else {"day": day, "count": 0}
        kept["count"] = int(kept.get("count") or 0) + 1
        _write_json(folder / FILE, kept)
    limit = settings.get("daily_limit", DEFAULT_LIMIT)
    quiet = in_quiet(settings.get("quiet") or [], stamp, zone)
    if quiet:
        # one notification sums up what came hushed, when the quiet hours end
        _hold(folder, quiet_end(settings.get("quiet") or [], stamp, zone))
    return quiet or (limit > 0 and kept["count"] > limit)


RECAP_FILE = "quiet_recap.json"


def quiet_end(quiet: list[str], now: float, zone: str = "") -> float:
    """When the quiet hours around [now] end (unix seconds)."""
    from datetime import timedelta

    moment = _local(now, zone)
    end = moment.replace(hour=int(quiet[1][:2]), minute=int(quiet[1][3:]), second=0, microsecond=0)
    if end <= moment:
        end += timedelta(days=1)
    return end.timestamp()


def _hold(folder: Path, until: float) -> None:
    from .store import _exclusive, _read_json, _write_json

    with _exclusive(folder):
        kept = _read_json(folder / RECAP_FILE)
        kept = kept if isinstance(kept, dict) else {}
        _write_json(folder / RECAP_FILE, {"held": int(kept.get("held") or 0) + 1, "until": max(float(kept.get("until") or 0), until)})


def recap_due(folder: Path, now: Optional[float] = None) -> int:
    """How many pushes came hushed in the quiet hours that just ended (0 when none, or when they go on); counted once."""
    from .store import _exclusive, _read_json, _write_json

    stamp = time.time() if now is None else now
    with _exclusive(folder):
        kept = _read_json(folder / RECAP_FILE)
        if not isinstance(kept, dict) or not kept.get("held") or stamp < float(kept.get("until") or 0):
            return 0
        _write_json(folder / RECAP_FILE, {})
        # quiet hours that ended long ago (the server was off): nothing to sum up now
        return int(kept["held"]) if stamp - float(kept["until"]) < 6 * 3600 else 0


def recap_event(count: int, now: Optional[float] = None) -> dict[str, Any]:
    from . import events

    stamp = time.time() if now is None else now
    event = events.build(events.RECAP, identifier=events.event_id("recap", int(stamp)), now=stamp)
    event["count"] = max(1, min(int(count), 999))
    return event
