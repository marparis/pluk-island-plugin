# After Hermes Conduit's notifier plugin (hermes-conduit-notifier 0.293.0, pulse_access.py), changed for PLUK.
# MIT License, Copyright (c) 2026 Hermes Conduit contributors: see LICENSE-CONDUIT in this folder.
"""What Pulse lost sight of.

After hermes-conduit-notifier 0.293.0 (pulse_access.py, commit 8111907; MIT License, Copyright (c) 2026 Hermes Conduit
contributors, see LICENSE-CONDUIT in this folder). Conduit's reads the iPhone's synced calendar and reminders; PLUK has
no phone store, so this one looks at what PLUK reads instead:

- the Google Calendar, read through Hermes' google-workspace connection (../calendar_today.py): lost when its latest
  read failed or found it disconnected and the last good read is over STALE_S old. A calendar never connected is the
  user's choice and never listed;
- a phone that gave an agent its calendar (phone_access.py, right "calendar.read"): lost when the phone hasn't
  reached the server (its pairing's ``seen_at``, refreshed each time the app opens) in STALE_S.

``lost`` lists each, for the Pulse screen's banner (the feed's ``lost_access``), which the apps word themselves.
Nothing while Pulse is off. Only a device's name and times come out, never its token or key. It reads two small
files; nothing runs in the background for it.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger(__name__)

# Two days, so a phone left a day without PLUK opening doesn't warn.
STALE_S = 48 * 3600.0
CALENDAR, PHONE = "calendar", "phone"


def _seen(value: Any) -> Optional[float]:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0 else None


def calendar(now: float) -> Optional[dict[str, Any]]:
    """The Google Calendar, when it stopped answering: {"source": CALENDAR, "since", "why": "failed" |
    "disconnected", "what": ["calendar"]}; None otherwise."""
    try:
        from .. import calendar_today

        kept = calendar_today.health()
    except Exception:  # noqa: BLE001 — nothing said when it can't tell
        logger.debug("pluk_notify: Pulse couldn't read the calendar's health", exc_info=True)
        return None
    ok_at = _seen(kept.get("ok_at"))
    if ok_at is None or kept.get("last") not in ("failed", "disconnected") or now - ok_at < STALE_S:
        return None
    return {"source": CALENDAR, "since": ok_at, "why": kept["last"], "what": ["calendar"]}


def phone(now: float) -> Optional[dict[str, Any]]:
    """The phone that shares its calendar with an agent, when it hasn't reached the server in STALE_S:
    {"source": PHONE, "device", "since", "what": ["calendar"]}; the one gone longest when two are; None otherwise."""
    try:
        from .. import phone_access
        from ..store import Store

        store = Store()
        devices = store.devices()
        stale = []
        for device_id, rights in phone_access._grants(store).items():
            if not any("calendar.read" in granted for granted in rights.values()):
                continue
            device = devices.get(device_id)
            seen = _seen((device or {}).get("seen_at"))
            if device is None or seen is None or now - seen < STALE_S:
                continue
            stale.append({"source": PHONE, "device": str(device.get("name") or "")[:60], "since": seen,
                          "what": ["calendar"]})
    except Exception:  # noqa: BLE001 — nothing said when it can't tell
        logger.debug("pluk_notify: Pulse couldn't read the phones' last visit", exc_info=True)
        return None
    return min(stale, key=lambda entry: entry["since"], default=None)


def lost(pulse_store: Any, home: Optional[Path], now: float) -> list[dict[str, Any]]:
    """Every source Pulse lost sight of, the calendar first; none while Pulse is off or with no home to read."""
    if home is None or not pulse_store.get("enabled"):
        return []
    return [entry for entry in (calendar(now), phone(now)) if entry]
