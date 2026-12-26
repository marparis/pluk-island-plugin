"""Notifications cleared on every device once read or answered on one.

After hermes-conduit-notifier 0.313.0 (notifications_clear.py; MIT License, Copyright (c) 2026 Hermes Conduit
contributors, see LICENSE-CONDUIT). Conduit sends its clears through its relay; PLUK sends them through Firebase, as
the quiet events the app already knows, so no app change is needed for the phone:

- "completion": a chat was read on one device. Its reply notification goes off the others: events.SEEN, the same push
  as POST /seen.
- "waiting": an approval or a question was answered on one device. Its notification goes off the others:
  events.RESOLVED with the request's id, the same push the hooks send when Hermes says a wait ended.

A clear carries ids only (a kind, the profile, the session id, the request id): never a title, a question or a
command. Each push is a quiet data message (no sound, the phone wakes for a second to take a notification off, and
does nothing else), and the device that cleared it is not woken at all. The same target cleared again within
COALESCE_S is one clear, one push. The PC, which has no Firebase, asks for them with GET /notifications/clears?after=
(a sequence number) while it shows notifications; the last MAX_CLEARS of the last KEEP_S are kept in
notifications_clear.json, under a lock of its own. An unreadable file counts as no clears: a fault here can only leave
a notification standing.
"""

from __future__ import annotations

import logging
import re
import time
from typing import Any, Callable, Optional

from . import events

logger = logging.getLogger("hermes.plugins.pluk_notify")

FILE = "notifications_clear.json"
LOCK_DIR = ".notifications_clear_lock"
KINDS = ("completion", "waiting")
KEEP_S = 24 * 3600
MAX_CLEARS = 200
COALESCE_S = 30.0
_REQUEST_ID = re.compile(r"^[A-Za-z0-9_.:-]{1,128}\Z")
_DEVICE = re.compile(r"^[A-Za-z0-9_-]{6,64}\Z")


class ClearError(ValueError):
    pass


def validate(body: Any) -> dict[str, str]:
    """The clear a request names, ids only; ClearError when malformed or it names nothing to clear."""
    if not isinstance(body, dict):
        raise ClearError("Expected a JSON object")
    kind = body.get("kind") or "completion"
    if kind not in KINDS:
        raise ClearError("kind is completion or waiting")
    profile = body.get("profile", "default")
    if not isinstance(profile, str) or events.profile_name(profile) != profile:
        raise ClearError("profile names a Hermes profile")
    session_id = body.get("session_id") or ""
    if session_id and not events.routing_id(session_id):
        raise ClearError("session_id is a session id")
    request_id = body.get("request_id") or ""
    if request_id and (not isinstance(request_id, str) or not _REQUEST_ID.match(request_id)):
        raise ClearError("request_id is a request's id")
    device_id = body.get("device_id") or ""
    if device_id and (not isinstance(device_id, str) or not _DEVICE.match(device_id)):
        raise ClearError("device_id is a device's id")
    if kind == "completion" and not session_id:
        raise ClearError("a completion clear names its session_id")
    if kind == "waiting" and not request_id:
        raise ClearError("a waiting clear names its request_id")
    return {"kind": kind, "profile": profile, "session_id": session_id, "request_id": request_id, "device_id": device_id}


def _kept(value: Any, now: float) -> tuple[int, list[dict[str, Any]]]:
    value = value if isinstance(value, dict) else {}
    seq = value.get("seq") if isinstance(value.get("seq"), int) and not isinstance(value.get("seq"), bool) else 0
    rows = [row for row in value.get("clears") or [] if isinstance(row, dict) and isinstance(row.get("seq"), int)
            and isinstance(row.get("at"), (int, float)) and now - float(row["at"]) < KEEP_S]
    return max(0, seq), rows[-MAX_CLEARS:]


def record(clear: dict[str, str], *, now: Optional[float] = None, folder: Any = None) -> tuple[dict[str, Any], bool]:
    """Keeps [clear]; (its entry, whether it is new). The same target within COALESCE_S gives the first entry back."""
    from .store import _exclusive, _read_json, _write_json, data_dir

    stamp = time.time() if now is None else now
    where = folder if folder is not None else data_dir()
    target = {key: clear.get(key, "") for key in ("kind", "profile", "session_id", "request_id")}
    with _exclusive(where / LOCK_DIR):  # its own: a clear may be kept while the store's lock is held
        seq, rows = _kept(_read_json(where / FILE), stamp)
        for row in reversed(rows):
            if stamp - float(row["at"]) >= COALESCE_S:
                break
            if all(row.get(key, "") == value for key, value in target.items()):
                return row, False
        seq += 1
        entry = {"seq": seq, "at": stamp, **target, "from": clear.get("device_id", "")}
        rows = (rows + [entry])[-MAX_CLEARS:]
        _write_json(where / FILE, {"seq": seq, "clears": rows})
    return entry, True


def after(seq: Any, *, now: Optional[float] = None, folder: Any = None) -> dict[str, Any]:
    """The clears after [seq], oldest first, and the newest seq ("seq"), for the PC."""
    from .store import _read_json, data_dir

    stamp = time.time() if now is None else now
    where = folder if folder is not None else data_dir()
    since = seq if isinstance(seq, int) and not isinstance(seq, bool) else 0
    try:
        current, rows = _kept(_read_json(where / FILE), stamp)
    except Exception:  # noqa: BLE001 - no clears: a notification may stay, nothing worse
        return {"seq": since, "clears": []}
    return {"seq": current, "clears": [{key: row.get(key, "") for key in ("seq", "at", "kind", "profile", "session_id",
                                                                          "request_id", "from")}
                                       for row in rows if row["seq"] > since]}


def event_for(entry: dict[str, Any]) -> dict[str, Any]:
    """The quiet push the app already handles for this clear."""
    kind = events.SEEN if entry["kind"] == "completion" else events.RESOLVED
    return events.build(kind, identifier=events.event_id("clear", entry["seq"], entry["kind"], entry["profile"],
                                                         entry["session_id"], entry["request_id"]),
                        profile=entry["profile"], session_id=entry["session_id"], request_id=entry["request_id"])


def clear(body: Any, *, deliver: Optional[Callable[..., dict[str, Any]]] = None, now: Optional[float] = None) -> dict[str, Any]:
    """A device read a chat or answered a wait: kept for the PC, and pushed (quietly) to the other devices."""
    chosen = validate(body)
    entry, fresh = record(chosen, now=now)
    sent = 0
    if fresh:
        if deliver is None:
            from . import delivery

            deliver = delivery.deliver
        result = deliver(event_for(entry), skip_device=chosen["device_id"] or None)
        sent = int(result.get("sent") or 0)
        if chosen["kind"] == "completion":
            from .store import Store

            Store().note_seen(chosen["profile"], chosen["session_id"], now)  # GET /seen keeps working
    return {"seq": entry["seq"], "sent": sent, "coalesced": not fresh}


def note_resolved(entry: Optional[dict[str, Any]], *, folder: Any = None) -> None:
    """A wait Hermes says ended (the hooks push RESOLVED themselves): kept for the PC too. Never raises."""
    if not entry:
        return
    try:
        request_id = str(entry.get("id") or "")
        session_id = events.routing_id(str(entry.get("session_id") or ""))
        if not _REQUEST_ID.match(request_id):
            return
        record({"kind": "waiting", "profile": events.profile_name(entry.get("profile")), "session_id": session_id,
                "request_id": request_id}, folder=folder)
    except Exception:  # noqa: BLE001 - the phone's own clear already went
        logger.debug("pluk_notify: a resolved wait was not kept for the PC", exc_info=True)
