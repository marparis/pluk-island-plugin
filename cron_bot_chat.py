"""A scheduled job delivered to a bot's Bot Chat just shows its report there: no turn, no model call.

After Hermes Conduit's ``cron_bot_chat.py`` (MIT, (c) 2026 Hermes Conduit contributors; see LICENSE-CONDUIT), made
smaller. Hermes delivers ``deliver: bot-chat[:<profile>]`` as a real turn (``cron.scheduler_delivery``
``_deliver_to_bot_chat``): the bot reads the report and answers it, a model call on every run. Each job has a choice,
kept in the plugin's settings (``Store.cron_act``):

- Just show it (the default): the report is written into the Bot Chat as a note, the way Hermes writes a cron result
  into a local chat (``gateway.session_cron.deliver_to_local_chat``): no turn, and the bot reads it as context on its
  next turn.
- Let the bot act on it: Hermes' own delivery, a turn, as before.

Whenever the note cannot be written here (an older Hermes without the note, the chat's owner in another process, no
Bot Chat yet, a report that cannot be redacted), Hermes' own delivery runs: the report always arrives, at worst as a
turn. Installed once per process; a copy an earlier load of the plugin left in place is unwrapped, never stacked, and
``uninstall`` puts Hermes' own back when it is still ours (so reloading the plugin does not pile copies up).
"""

from __future__ import annotations

import functools
import importlib
import logging
import re
import threading
from pathlib import Path
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)

DELIVERY = "cron.scheduler_delivery"
LOCAL_NOTE = "gateway.session_cron"
METHOD = "_deliver_to_bot_chat"
_GUARD = "__pluk_cron_bot_chat__"
HEADER = '[Scheduled job "{name}" report: shown in the chat, no reply asked for]'

# Hermes' no-notification marker opening or closing a report ("[SILENT] No changes", "Nothing new. [SILENT]"): never shown
# in the chat as part of the report's words (hermes-conduit 0.343.19, iOS #5429).
_SILENT_HEAD = re.compile(r"\A\s*\[silent\][ \t]*[:.\-]?\s*", re.IGNORECASE)
_SILENT_TAIL = re.compile(r"\s*\[silent\][\s.!*_`]*\Z", re.IGNORECASE)

_lock = threading.Lock()
_installed: Optional[tuple[Any, Callable[..., Any], Callable[..., Any]]] = None


def lets_act(job: Any, acting: Callable[[], set] | None = None) -> bool:
    """Whether the user chose "Let the bot act on it" for this job (unreadable: the report just shows)."""
    job_id = job.get("id") if isinstance(job, dict) else None
    if not isinstance(job_id, str) or not job_id:
        return False
    try:
        if acting is None:
            from .store import Store

            return job_id in Store().cron_act()
        return job_id in acting()
    except Exception:  # noqa: BLE001
        logger.debug("pluk_notify: cron Bot Chat setting unreadable", exc_info=True)
        return False


def _target_home(profile: str) -> Path:
    from hermes_constants import get_hermes_home

    if not profile:
        return Path(get_hermes_home()).resolve()
    from hermes_cli.profiles import get_profile_dir

    return Path(get_profile_dir(profile)).resolve()


def _bot_chat(home: Path) -> Optional[str]:
    from tools.bot_live_delivery import _bot_chat_tip

    return _bot_chat_tip(home)


def without_silent(text: str) -> str:
    """The report without a [SILENT] marker at its start or end; the rest as it is."""
    return _SILENT_TAIL.sub("", _SILENT_HEAD.sub("", text, count=1), count=1)


def note_text(job: Any, content: Any, redact: Callable[[str, str], str]) -> Optional[str]:
    """The note: a header the bot reads as "nobody asked you to act", then the report (without a [SILENT] marker),
    redacted as Hermes' own delivery redacts it. None when it cannot be redacted (Hermes' own delivery then runs)."""
    job = job if isinstance(job, dict) else {}
    name = str(job.get("name") or job.get("id") or "?")
    text = without_silent(content if isinstance(content, str) else str(content or ""))
    try:
        name, text = redact(name, "job name"), redact(text, "bot-chat payload")
    except Exception:  # noqa: BLE001
        return None
    name = " ".join(str(name).replace('"', "'").split()) or "?"
    return HEADER.format(name=name) + "\n\n" + str(text)


def show(job: dict, content: str, profile: str, *, for_failure: bool = False) -> Optional[str]:
    """Writes the report as a note in the Bot Chat. None once written; else why not (and Hermes' own delivery runs)."""
    delivery = importlib.import_module(DELIVERY)
    cron = importlib.import_module(LOCAL_NOTE)
    redact = getattr(delivery, "_redact_cron_payload", None)
    if not callable(redact):
        return "no redaction"
    home = _target_home(profile)
    chat = _bot_chat(home)
    if not chat:
        return "no Bot Chat yet"
    if cron.owner_for_home(home) is None:
        return "the Bot Chat's owner runs elsewhere"
    text = note_text(job, content, redact)
    if text is None:
        return "not redactable"
    return cron.deliver_to_local_chat(home, chat, text, diagnostic=for_failure)


def _replacement(original: Callable[..., Any]) -> Callable[..., Any]:
    def _deliver_to_bot_chat(job: dict, content: str, profile: str, *args: Any, **kwargs: Any) -> Any:
        for_failure = bool(kwargs.get("for_failure", args[0] if args else False))
        if not lets_act(job):
            try:
                if show(job, content, profile, for_failure=for_failure) is None:
                    logger.info("pluk_notify: job %s's report shown in the Bot Chat (no turn)", job.get("id", "?"))
                    return None
            except Exception:  # noqa: BLE001 - Hermes' own delivery is next: the report always arrives
                logger.info("pluk_notify: cron report not shown as a note; Hermes delivers it", exc_info=True)
        return original(job, content, profile, *args, **kwargs)

    functools.update_wrapper(_deliver_to_bot_chat, original)
    setattr(_deliver_to_bot_chat, _GUARD, True)
    return _deliver_to_bot_chat


def supported() -> bool:
    """Whether this Hermes delivers to a Bot Chat and can write a cron result into a chat as a note."""
    try:
        delivery = importlib.import_module(DELIVERY)
        cron = importlib.import_module(LOCAL_NOTE)
    except Exception:  # noqa: BLE001
        return False
    return (callable(getattr(delivery, METHOD, None)) and callable(getattr(delivery, "_redact_cron_payload", None))
            and callable(getattr(cron, "deliver_to_local_chat", None)) and callable(getattr(cron, "owner_for_home", None)))


def install() -> bool:
    global _installed
    with _lock:
        if _installed is not None:
            return True
        if not supported():
            return False
        module = importlib.import_module(DELIVERY)
        own = getattr(module, METHOD)
        while callable(own) and getattr(own, _GUARD, False):  # an earlier load's copy: unwrap, never stack
            own = getattr(own, "__wrapped__", None)
        if not callable(own):
            return False
        replacement = _replacement(own)
        setattr(module, METHOD, replacement)
        _installed = (module, own, replacement)
        return True


def uninstall() -> None:
    global _installed
    with _lock:
        installed, _installed = _installed, None
    if installed is not None:
        module, own, replacement = installed
        if getattr(module, METHOD, None) is replacement:
            setattr(module, METHOD, own)
