"""A script-only scheduled job's output goes to « Reçus » too.

Hermes' Inbox takes a run's session, and a script-only job (``no_agent``) has none: ``deliver: inbox`` is refused for
it (``cron.inbox``: "deliver 'inbox' needs an agent run"), so such a job could only stay silent or write to a messaging
platform. The plugin keeps « Reçus » itself (received.py): here it is given what a script printed.

Every job's result, an agent's or a script's, leaves through ``cron.scheduler_delivery._deliver_result(job, content,
...)``. That function is wrapped: for a script-only job whose output says something, the words are filed in « Reçus »
first, then Hermes' own delivery runs unchanged (a job set on ``local`` sends nowhere else; one set on a platform still
writes there). A script that prints nothing, or Hermes' silent marker, files nothing. An agent's job is left to the
hook that sees its run end (hooks.post_llm_call), which has its session.

Installed once per process like cron_bot_chat.py: a copy an earlier load left in place is unwrapped, never stacked, and
``uninstall`` puts Hermes' own back when it is still ours. A Hermes without this function: nothing is wrapped and
nothing changes.
"""

from __future__ import annotations

import functools
import importlib
import logging
import threading
import time
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)

DELIVERY = "cron.scheduler_delivery"
# Modules that may hold their own name for the function (``from ... import _deliver_result``): each is given the copy.
HOLDERS = (DELIVERY, "cron.scheduler")
METHOD = "_deliver_result"
_GUARD = "__pluk_cron_received__"
FAILED = "[failed] "

_lock = threading.Lock()
_installed: Optional[tuple[Callable[..., Any], Callable[..., Any], list[Any]]] = None


def run_id(job_id: str, now: float) -> str:
    """The name a script's run takes in « Reçus » (it has no session): script_<job>_<when>."""
    return f"script_{job_id}_{time.strftime('%Y%m%d_%H%M%S', time.gmtime(now))}"


def file_script(job: Any, content: Any, profile: str, *, for_failure: bool = False, folder: Any = None,
                now: float | None = None) -> bool:
    """Files a script-only job's output. False when it is not one, or says nothing."""
    from . import events, received

    if not isinstance(job, dict) or job.get("no_agent") is not True:
        return False
    job_id = job.get("id")
    if not isinstance(job_id, str) or not job_id or not isinstance(content, str):
        return False
    if not content.strip() or events.is_silent_response(content):
        return False
    stamp = time.time() if now is None else now
    words = (FAILED if for_failure else "") + content.strip()
    return received.add(profile, run_id(job_id, stamp), job_id, job.get("name"), words, folder=folder, now=stamp,
                        script=True)


def _run_session(job: dict) -> str:
    """The session of this fire's run, as Hermes' own Inbox finds it (cron.inbox): the job's run whose execution is
    this fire's. "" when it cannot be told."""
    from cron import inbox
    from persistence_assembly import open_persistence, profile_scope

    found = inbox._run_session(open_persistence(profile_scope()), job)
    return found if isinstance(found, str) else ""


def file_agent(job: Any, content: Any, profile: str, *, folder: Any = None, now: float | None = None,
               session: Callable[[dict], str] = _run_session) -> bool:
    """Files an agent's run whose job delivers to the Inbox, from the delivery itself. The hook that sees the run end
    (hooks.post_llm_call) files it too, by the run Hermes says the turn is inside; this is the second way, for a
    Hermes where that cannot be read: since 1.0 a run's session is named like a local chat, and on 2026-12-29 nothing
    reached « Reçus » for that reason. The same session filed twice is one item (received.add). False when it is not
    such a run, says nothing, or its session cannot be found."""
    from . import events, received, unasked

    if not isinstance(job, dict) or job.get("no_agent") is True or not isinstance(content, str):
        return False
    job_id, deliver = job.get("id"), job.get("deliver")
    if not isinstance(job_id, str) or not job_id or not isinstance(deliver, str):
        return False
    if not any(part.strip().lower() == "inbox" for part in deliver.split(",")):
        return False
    body = events.plain_text(content)
    if not body or events.is_silent_response(content) or unasked.is_nothing_new(body):
        return False
    try:
        session_id = session(job)
    except Exception:  # noqa: BLE001 - a Hermes without it
        return False
    if not session_id:
        return False
    try:
        from . import cron_runs

        cron_runs.remember(session_id, job_id)
    except Exception:  # noqa: BLE001
        pass
    return received.add(profile, session_id, job_id, job.get("name"), body, folder=folder, now=now)


def _replacement(original: Callable[..., Any], profile: Callable[[], str]) -> Callable[..., Any]:
    def _deliver_result(job: Any, content: Any, *args: Any, **kwargs: Any) -> Any:
        try:
            if file_script(job, content, profile(), for_failure=bool(kwargs.get("for_failure", False))):
                logger.info("pluk_notify: script job %s's output filed in the Inbox", job.get("id", "?"))
            elif not kwargs.get("for_failure") and file_agent(job, content, profile()):
                logger.info("pluk_notify: job %s's run filed in the Inbox", job.get("id", "?"))
        except Exception:  # noqa: BLE001 - Hermes' own delivery always runs
            logger.info("pluk_notify: a script job's output was not filed", exc_info=True)
        return original(job, content, *args, **kwargs)

    functools.update_wrapper(_deliver_result, original)
    setattr(_deliver_result, _GUARD, True)
    return _deliver_result


def install(profile: Callable[[], str]) -> bool:
    global _installed
    with _lock:
        if _installed is not None:
            return True
        try:
            module = importlib.import_module(DELIVERY)
        except Exception:  # noqa: BLE001 - a Hermes without it
            return False
        own = getattr(module, METHOD, None)
        while callable(own) and getattr(own, _GUARD, False):  # an earlier load's copy: unwrap, never stack
            own = getattr(own, "__wrapped__", None)
        if not callable(own):
            return False
        replacement = _replacement(own, profile)
        holders = []
        for name in HOLDERS:
            try:
                holder = importlib.import_module(name)
            except Exception:  # noqa: BLE001
                continue
            held = getattr(holder, METHOD, None)
            if held is own or (callable(held) and getattr(held, _GUARD, False)):
                setattr(holder, METHOD, replacement)
                holders.append(holder)
        _installed = (own, replacement, holders)
        return bool(holders)


def uninstall() -> None:
    global _installed
    with _lock:
        installed, _installed = _installed, None
    if installed is not None:
        own, replacement, holders = installed
        for holder in holders:
            if getattr(holder, METHOD, None) is replacement:
                setattr(holder, METHOD, own)
