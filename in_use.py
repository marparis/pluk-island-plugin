"""Whether the user is at the computer, in PLUK Island or PLUK Cockpit: then a chat's reply sends no push to the phone.

After Hermes Conduit's ``chat_on_screen.computer_in_use`` (MIT, (c) 2026 Hermes Conduit contributors; see
LICENSE-CONDUIT): while Conduit for desktop is in use, the computer shows each finished turn itself, and the phone
buzzing too only doubles it.

The Island and the Cockpit say so: ``POST /in-use`` with ``{"device": "island" | "cockpit", "hold_s": seconds}`` while
their window is in front and was used in the last two minutes, renewed while that holds, and ``hold_s`` 0 when it no
longer does. One small file per device under the plugin's folder (``in-use-<device>.json``), written whole; the
Dashboard writes it, the turn's hooks only read it.

Only the reply push follows this. Approvals, questions, failures, Pulse and scheduled jobs' replies, and calls still go
to the phone. A file that cannot be read, has the wrong shape or holds longer than ``MAX_HOLD_S`` from now counts as
"not in use": a fault here can only let a push through. Nothing runs in the background: the hold is a date in a file.
"""

from __future__ import annotations

import contextlib
import json
import math
import os
import tempfile
import time
from pathlib import Path
from typing import Any

DEVICES = ("island", "cockpit")
MAX_HOLD_S = 600


def _file(folder: Path, device: str) -> Path:
    return Path(folder) / f"in-use-{device}.json"


def parse(body: Any) -> tuple[str, float]:
    """(device, hold seconds) from a request body; ValueError for one that is not."""
    if not isinstance(body, dict):
        raise ValueError("Expected a JSON object with device and hold_s")
    device = body.get("device")
    if device not in DEVICES:
        raise ValueError(f"device must be one of {', '.join(DEVICES)}")
    hold = body.get("hold_s")
    if not isinstance(hold, (int, float)) or isinstance(hold, bool) or not 0 <= hold <= MAX_HOLD_S:
        raise ValueError(f"hold_s must be a number of seconds from 0 to {MAX_HOLD_S}")
    return device, float(hold)


def mark(folder: Path, device: str, hold_s: float, *, now: float | None = None) -> bool:
    """Records that ``device`` is in use for ``hold_s`` more seconds, or no longer (0 removes its file)."""
    if device not in DEVICES:
        raise ValueError(f"device must be one of {', '.join(DEVICES)}")
    path = _file(folder, device)
    if not isinstance(hold_s, (int, float)) or isinstance(hold_s, bool) or not hold_s > 0:
        with contextlib.suppress(FileNotFoundError):
            path.unlink()
        return False
    now = time.time() if now is None else now
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump({"until": now + float(min(hold_s, MAX_HOLD_S))}, handle)
        os.replace(temporary, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temporary)
        raise
    return True


def in_use(folder: Path, *, now: float | None = None) -> bool:
    """True while the Island or the Cockpit says it is in use."""
    now = time.time() if now is None else now
    for device in DEVICES:
        try:
            raw = json.loads(_file(folder, device).read_text(encoding="utf-8"))
        except (OSError, ValueError, RecursionError):
            continue
        until = raw.get("until") if isinstance(raw, dict) else None
        if (isinstance(until, (int, float)) and not isinstance(until, bool) and math.isfinite(until)
                and now < until <= now + MAX_HOLD_S):
            return True
    return False
