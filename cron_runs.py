"""Which scheduled job a session is the run of.

Hermes named a run's session ``cron_<job>_<when>``, and the plugin read the job from that name. Since Hermes 1.0 a
gateway that owns the scheduler runs the job in a session of its own, named like any local chat (``local-<hex>``):
nothing in the name says it is a run, so nothing was filed in « Reçus », no watch was counted and the run was not
known as unattended (seen on 2026-12-29: every job delivered to the Inbox, an empty « Reçus »).

Hermes says which run the current code is inside (``gateway.session_cron.current_execution()``, a ContextVar bound
for the fire; ``cron.execution_identity.current_cron_execution()`` for plugins). It is read here, inside the run (a
hook of its turn), and remembered for that session: a later question about the same session, outside the run, still
has its answer. The old name is still read first.
"""

from __future__ import annotations

import re
import threading
from typing import Any, Callable, Optional

_NAMED = re.compile(r"^cron_([A-Za-z0-9]{4,64})_")
_JOB = re.compile(r"^[A-Za-z0-9_.\-]{1,64}$")
MAX_KNOWN = 500

_lock = threading.Lock()
_known: dict[str, str] = {}


def _from_gateway() -> Optional[tuple[str, str]]:
    """(session, job) of the run this context is inside, by the gateway's own binding; None outside one."""
    from gateway.session_cron import current_execution

    bound = current_execution()
    if isinstance(bound, tuple) and len(bound) >= 3 and isinstance(bound[1], str) and isinstance(bound[2], str):
        return bound[1], bound[2]
    return None


def _from_identity() -> Optional[str]:
    """The job of the run this context is inside (Hermes' word for plugins); None outside one."""
    from cron.execution_identity import current_cron_execution

    execution = current_cron_execution()
    job_id = getattr(execution, "job_id", None)
    return job_id if isinstance(job_id, str) else None


def _current(session_id: str, gateway: Callable[[], Any], identity: Callable[[], Any]) -> str:
    try:
        bound = gateway()
    except Exception:  # noqa: BLE001 - a Hermes without it
        bound = None
    if bound is not None:
        # the gateway names the run's session: another session's question, asked inside this run, is not answered
        return bound[1] if bound[0] == session_id else ""
    try:
        job_id = identity()
    except Exception:  # noqa: BLE001
        job_id = None
    return job_id if isinstance(job_id, str) else ""


def job_of(session_id: Any, *, gateway: Callable[[], Any] = _from_gateway,
           identity: Callable[[], Any] = _from_identity) -> str:
    """The job [session_id] is a run of, "" when it is not one (or cannot be told)."""
    if not isinstance(session_id, str) or not session_id:
        return ""
    named = _NAMED.match(session_id)
    if named:
        return named.group(1)
    with _lock:
        known = _known.get(session_id)
    if known:
        return known
    job_id = _current(session_id, gateway, identity)
    if not job_id or not _JOB.match(job_id):
        return ""
    with _lock:
        _known[session_id] = job_id
        while len(_known) > MAX_KNOWN:
            del _known[next(iter(_known))]
    return job_id


def remember(session_id: Any, job_id: Any) -> None:
    """Said from where both are known (the delivery of a run): later questions about that session have their answer."""
    if isinstance(session_id, str) and session_id and isinstance(job_id, str) and _JOB.match(job_id):
        with _lock:
            _known[session_id] = job_id
            while len(_known) > MAX_KNOWN:
                del _known[next(iter(_known))]


def is_run(session_id: Any) -> bool:
    return bool(job_of(session_id))


def forget() -> None:
    with _lock:
        _known.clear()
