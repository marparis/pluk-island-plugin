# Taken from Hermes Conduit's notifier plugin (hermes-conduit-notifier v0.238.1, room_memory.py and review_notices.py).
# MIT License, Copyright (c) 2026 Hermes Conduit contributors: see LICENSE-CONDUIT in this folder.
# Changed for PLUK Island: the Pulse parts only (PLUK has no group rooms, and does not touch the self-improvement
# notices setting); PLUK's Pulse store; its own guard flags and on-duty lists, apart from Conduit's.
"""Pulse's own turns stay out of Hermes' memory.

Pulse's turns are hidden asks the plugin sends into the Pulse chat a few times a day, each with tens of thousands of
characters of context that mostly repeat the last one, and a short delivery check every few hours. Hermes treats them
as the user's, in two places:

- the external memory provider (Honcho, Hindsight and the rest): every one was retained and recalled against, and a
  provider that reprocesses a session's document on each append did so for the whole, ever longer chat (Conduit
  notifier #633: about $2 a day on the provider's model). Pulse keeps its own memory, so its turns reach no provider:
  no retain, no recall and no turn tick for one, and the chat's session end and pre-compress summary see the user's
  own turns there with Pulse's left out (Conduit's room_memory, plugin 0.147.1);
- Hermes' own background review (``memory.nudge_interval``: every tenth user turn a fork reads the chat and writes
  MEMORY.md, USER.md and skills): a review a Pulse ask set off doesn't run, and any other one reads the chat with
  Pulse's turns left out, so a morning brief's items aren't saved again, reworded, each day. A review the user asked
  for still runs, without Pulse's turns (Conduit's review_notices, plugin 0.214.0, hermes-conduit#3515).

A Pulse ask is told apart as Pulse's note hook tells it (pulse.pre_llm_call): it holds the whole text of an attempt
this profile's Pulse store sent. Anything unreadable counts as the user's, so a turn is only kept out when it is surely
Pulse's; anything unexpected runs Hermes' own code as Hermes called it.
"""

from __future__ import annotations

import contextlib
import functools
import hashlib
import logging
import re
import sqlite3
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Optional

from . import on_duty
from .pulse_store import DB_NAME as PULSE_DB

logger = logging.getLogger(__name__)

# Hermes' own budget for a read-only reader (hermes_state): a rollback-journal store keeps readers waiting while
# another process commits, and a WAL writer's checkpoint shows them "disk I/O error" for a few milliseconds.
READ_TIMEOUT = 5.0
READ_RETRIES, READ_RETRY_PAUSE = 3, 0.05
# Set on a MemoryManager: the profile home it reads Pulse's store from.
HOME = "_pluk_pulse_fence_home"
_GUARD_FLAG = "__pluk_pulse_memory_fence__"
_REVIEW_FLAG = "__pluk_pulse_review_fence__"
# Every load's guards on duty (on_duty, Conduit notifier#1196).
ON_DUTY = "pluk_notify_pulse_memory_fences"
REVIEW_ON_DUTY = "pluk_notify_pulse_review_fences"
# The tag every attempt's text holds (pulse_delivery.new_tag: "p", 8 hex digits, "-", the attempt's number). Every
# ask names Pulse (pulse.pre_llm_call reads only those).
PULSE_TAG = re.compile(r"\bp[0-9a-f]{8}-[0-9]+\b")
PULSE_NAME = "Pulse"
# A whole text shorter than this (a delivery check's line) is easy to quote, so only the ask itself matches it, by
# its digest.
QUOTABLE = 500

_lock = threading.Lock()
# The MemoryManager this load guards, and each method name -> (Hermes' own method, this load's guard)
_guarded_class: Any = None
_guarded: dict[str, tuple[Callable[..., Any], Callable[..., Any]]] = {}
# The background review module this load wrapped, and (Hermes' own function, this load's wrapper)
_review_module: Any = None
_review: Optional[tuple[Callable[..., Any], Callable[..., Any]]] = None
_pulse_unread_count = 0


# Telling Pulse's turns apart ------------------------------------------------------------------------------------------

def pulse_asks(home: Any, texts: list[Any]) -> list[bool]:
    """Which of ``texts`` are Pulse's own asks: each holds the whole text of an attempt the profile's Pulse store sent.
    Anything unreadable counts as no, so a turn is only kept from the provider when it is surely Pulse's."""
    flags = [False] * len(texts)
    tags = {index: set(PULSE_TAG.findall(text)) for index, text in enumerate(texts)
            if isinstance(text, str) and PULSE_NAME in text}
    tags = {index: found for index, found in tags.items() if found}
    if not tags or home is None:
        return flags
    path = Path(home) / PULSE_DB
    wanted = sorted(set().union(*tags.values()))
    for attempt in range(READ_RETRIES + 1):
        try:
            if not path.exists():
                return flags
            sent = _sent(path, wanted)
            break
        except Exception as error:  # noqa: BLE001 - the turn then goes on as Hermes sends it
            if attempt == READ_RETRIES or "disk i/o error" not in str(error).lower():
                _pulse_unread()
                return flags
            time.sleep(READ_RETRY_PAUSE)
    for index, found in tags.items():
        flags[index] = any(_sent_as(sent[tag], texts[index]) for tag in found if tag in sent)
    return flags


def _sent(path: Path, wanted: list[str]) -> dict[str, tuple[Any, Any]]:
    """Each wanted tag's stored text and digest, from Pulse's store, read-only."""
    conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=READ_TIMEOUT)
    try:
        columns = {str(row[1]) for row in conn.execute("PRAGMA table_info(attempts)")}
        digest = "text_sha" if "text_sha" in columns else "''"
        sent: dict[str, tuple[Any, Any]] = {}
        for start in range(0, len(wanted), 500):
            chunk = wanted[start:start + 500]
            sent.update((tag, (text, sha)) for tag, text, sha in conn.execute(
                f"SELECT tag, text, {digest} FROM attempts WHERE tag IN ({','.join('?' * len(chunk))})",
                chunk).fetchall())
        return sent
    finally:
        conn.close()


def _sent_as(sent: tuple[Any, Any], text: str) -> bool:
    """Whether ``text`` is the attempt's ask. While Pulse keeps the attempt's whole text, the ask holds it. Once Pulse
    has cut a finished attempt to its first line (pulse_store.trim_finished), only the digest kept of the whole text
    can say, so a user quoting that first line isn't taken for Pulse. A store Pulse hasn't opened since digests came
    matches by text."""
    whole, digest = sent
    if not isinstance(whole, str) or not whole:
        return False
    # Hermes strips the text it hands a provider as the last message, so the ask then holds the attempt's text
    # without the whitespace around it. A digest is of the stripped text (pulse_store.text_digest), or of the whole
    # one for an older attempt: once that one is cut, the stripped ask matches it with its newline put back.
    if not isinstance(digest, str) or not digest:
        return whole.strip() in text
    if digest in (_digest(whole), _digest(whole.strip())) and len(whole) >= QUOTABLE:
        return whole.strip() in text
    return digest in (_digest(text), _digest(text.strip()), _digest(text + "\n"))


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()


def _pulse_unread() -> None:
    """Warns on the first failure and every 100th after: Pulse's turns then reach Hermes' memory as Hermes sends them,
    which an operator should see."""
    global _pulse_unread_count
    _pulse_unread_count += 1
    if _pulse_unread_count % 100 == 1:
        logger.warning("pluk_notify: couldn't read Pulse's store to tell its turns from the user's (%d times so far); "
                       "until it can be read, Pulse's turns reach Hermes' memory", _pulse_unread_count, exc_info=True)
    else:
        logger.debug("pluk_notify: couldn't read Pulse's store", exc_info=True)


def without_pulse(home: Any, messages: Any) -> Any:
    """``messages`` with Pulse's turns left out: each of its asks and what followed it (the reply, its tool calls) up
    to the next user message. The list itself when nothing in it is Pulse's."""
    if not isinstance(messages, list) or not messages:
        return messages
    asks = [i for i, row in enumerate(messages) if isinstance(row, dict) and row.get("role") == "user"]
    flags = pulse_asks(home, [messages[i].get("content") for i in asks])
    if not any(flags):
        return messages
    pulse = {i for i, flag in zip(asks, flags) if flag}
    kept, skipping = [], False
    for index, row in enumerate(messages):
        if isinstance(row, dict) and row.get("role") == "user":
            skipping = index in pulse
        if not skipping:
            kept.append(row)
    return kept


def review_snapshot(home: Any, messages: Any, explicit: bool = False) -> Any:
    """What Hermes' background review may read: ``messages`` with Pulse's turns left out, or None when it shouldn't
    run at all (an automatic review a Pulse ask set off: the last user message is Pulse's). ``explicit`` is a review
    the user asked for."""
    if not isinstance(messages, list):
        return messages
    asks = [row for row in messages if isinstance(row, dict) and row.get("role") == "user"]
    if not explicit and asks and pulse_asks(home, [asks[-1].get("content")])[0]:
        return None
    return without_pulse(home, messages)


def _hermes_home() -> Optional[Path]:
    try:
        from hermes_constants import get_hermes_home

        return Path(get_hermes_home())
    except Exception:  # noqa: BLE001 - no Hermes runtime here
        return None


def _home(manager: Any) -> Any:
    return getattr(manager, HOME, None) or _hermes_home()


def _pulse_ask(manager: Any, text: Any) -> bool:
    return pulse_asks(_home(manager), [text])[0]


# The memory provider (Hermes' MemoryManager) ----------------------------------------------------------------------------

def _guard(original: Callable[..., Any], wrapper: Callable[..., Any]) -> Callable[..., Any]:
    functools.update_wrapper(wrapper, original)
    setattr(wrapper, _GUARD_FLAG, True)
    return wrapper


# The wrappers take whatever Hermes passes and hand it on as it came, so a change to these signatures upstream can't
# break every chat.

def _initialize_all(original: Callable[..., Any]) -> Callable[..., Any]:
    def initialize_all(self: Any, *args: Any, **kwargs: Any) -> Any:
        setattr(self, HOME, kwargs.get("hermes_home") or _hermes_home())
        return original(self, *args, **kwargs)
    return _guard(original, initialize_all)


def _first(args: tuple, kwargs: dict, name: str) -> Any:
    return kwargs.get(name, args[0] if args else None)


def _replace_messages(self: Any, args: tuple, kwargs: dict, name: str = "messages") -> Optional[tuple]:
    """The call's arguments with Pulse's turns left out of its messages (and the same for ``evidence_messages``), or
    None when nothing is left of them."""
    home = _home(self)
    messages = _first(args, kwargs, name)
    kept = without_pulse(home, messages)
    if kept is not messages and not any(isinstance(row, dict) and row.get("role") != "system" for row in kept):
        return None  # nothing but the system prompt is left
    if name in kwargs:
        kwargs = {**kwargs, name: kept}
    elif args:
        args = (kept, *args[1:])
    if isinstance(kwargs.get("evidence_messages"), list):
        kwargs = {**kwargs, "evidence_messages": without_pulse(home, kwargs["evidence_messages"])}
    return args, kwargs


def _sync_all(original: Callable[..., Any]) -> Callable[..., Any]:
    def sync_all(self: Any, *args: Any, **kwargs: Any) -> Any:
        if _pulse_ask(self, _first(args, kwargs, "user_content")):
            return None
        if isinstance(kwargs.get("messages"), list):
            # A turn of the user's own in the Pulse chat: Pulse's earlier turns stay out. Hermes' sync_all takes
            # messages by keyword only.
            kwargs = {**kwargs, "messages": without_pulse(_home(self), kwargs["messages"])}
        return original(self, *args, **kwargs)
    return _guard(original, sync_all)


def _prefetch_all(original: Callable[..., Any]) -> Callable[..., Any]:
    def prefetch_all(self: Any, *args: Any, **kwargs: Any) -> Any:
        # Nothing recalled for a Pulse turn, as with no provider: its context is Pulse's own, and the whole ask would
        # be the query.
        if _pulse_ask(self, _first(args, kwargs, "query")):
            return ""
        return original(self, *args, **kwargs)
    return _guard(original, prefetch_all)


def _queue_prefetch_all(original: Callable[..., Any]) -> Callable[..., Any]:
    def queue_prefetch_all(self: Any, *args: Any, **kwargs: Any) -> Any:
        if _pulse_ask(self, _first(args, kwargs, "query")):
            return None
        return original(self, *args, **kwargs)
    return _guard(original, queue_prefetch_all)


def _on_turn_start(original: Callable[..., Any]) -> Callable[..., Any]:
    def on_turn_start(self: Any, *args: Any, **kwargs: Any) -> Any:
        message = kwargs.get("message", args[1] if len(args) > 1 else None)
        if _pulse_ask(self, message):
            return None
        # A turn after a Pulse ask has it as the person's last message (Hermes 0.23 passes it for a provider to redo
        # the prefetch queued after it). Pulse queued none, so the provider gets what a first turn gets.
        if _pulse_ask(self, kwargs.get("previous_message")):
            kwargs = {**kwargs, "previous_message": ""}
        return original(self, *args, **kwargs)
    return _guard(original, on_turn_start)


def _on_session_end(original: Callable[..., Any]) -> Callable[..., Any]:
    def on_session_end(self: Any, *args: Any, **kwargs: Any) -> Any:
        call = _replace_messages(self, args, kwargs)
        if call is None:
            return None  # only Pulse's turns: nothing of the user's to extract
        return original(self, *call[0], **call[1])
    return _guard(original, on_session_end)


def _on_pre_compress(original: Callable[..., Any]) -> Callable[..., Any]:
    def on_pre_compress(self: Any, *args: Any, **kwargs: Any) -> Any:
        call = _replace_messages(self, args, kwargs)
        if call is None:
            return ""
        return original(self, *call[0], **call[1])
    return _guard(original, on_pre_compress)


_WRAPPERS = {
    "initialize_all": _initialize_all,
    "sync_all": _sync_all,
    "prefetch_all": _prefetch_all,
    "queue_prefetch_all": _queue_prefetch_all,
    "on_turn_start": _on_turn_start,
    "on_session_end": _on_session_end,
    "on_pre_compress": _on_pre_compress,
}


# Hermes' background review ----------------------------------------------------------------------------------------------

def _session_home(agent: Any) -> tuple[bool, Optional[str]]:
    """Whether ``agent`` is a dashboard chat's, and the profile home that chat runs under (None for the gateway's
    own)."""
    server = sys.modules.get("tui_gateway.server")
    sessions = getattr(server, "_sessions", None)
    if not isinstance(sessions, dict):
        return False, None
    # Hermes' lock is reentrant, and the review runs on a thread of its own.
    with getattr(server, "_sessions_lock", None) or contextlib.nullcontext():
        records = list(sessions.values())
    for record in records:
        if isinstance(record, dict) and record.get("agent") is agent:
            home = record.get("profile_home") or getattr(server, "_hermes_home", None)
            return True, str(home) if home else None
    return False, None


def _fenced(agent: Any, args: tuple, kwargs: dict) -> Optional[tuple[tuple, dict]]:
    """The review's arguments with Pulse's turns left out of what it reads, or None when it shouldn't run: a Pulse ask
    set it off. Anything unexpected runs the review as Hermes called it."""
    try:
        if args:
            messages, rest, in_kwargs = args[0], args[1:], False
        else:
            messages, rest, in_kwargs = kwargs.get("messages_snapshot"), (), True
        found, home = _session_home(agent)
        if not found or not home:
            home = _hermes_home()
        kept = review_snapshot(home, messages, explicit=bool(kwargs.get("explicit")))
        if kept is None:
            return None
        if kept is messages:
            return args, kwargs
        return ((args, {**kwargs, "messages_snapshot": kept}) if in_kwargs else ((kept, *rest), kwargs))
    except Exception:  # noqa: BLE001 - never stop a review over the fence
        logger.debug("pluk_notify: couldn't fence the background review", exc_info=True)
        return args, kwargs


def _finish(agent: Any, review_run: Any) -> None:
    """Releases a review Hermes prepared that the fence stopped, the way Hermes ends one cancelled before it starts."""
    if review_run is None:
        return
    try:
        from agent.background_review import finish_background_review_run

        finish_background_review_run(agent, review_run)
    except Exception:  # noqa: BLE001 - an older Hermes has no review run to finish
        logger.debug("pluk_notify: couldn't finish a fenced background review", exc_info=True)


def _run_review(original: Callable[..., Any]) -> Callable[..., Any]:
    # Hands on whatever Hermes passes, so a change to the signature upstream can't stop reviews.
    def run_review_in_thread(agent: Any, *args: Any, **kwargs: Any) -> Any:
        fenced = _fenced(agent, args, kwargs)
        if fenced is None:
            _finish(agent, kwargs.get("review_run"))
            return None
        return original(agent, *fenced[0], **fenced[1])

    functools.update_wrapper(run_review_in_thread, original)
    setattr(run_review_in_thread, _REVIEW_FLAG, True)
    return run_review_in_thread


# Putting the fences on, and taking them off ---------------------------------------------------------------------------

def install() -> bool:
    """Fences Hermes' memory manager and its background review, once per process. Each method this Hermes has is
    guarded; one it lacks is named in the log, because whatever Hermes calls instead reaches memory unguarded. False
    when there's nothing to fence."""
    return _install_manager() | _install_review()


def _install_manager() -> bool:
    global _guarded_class
    with _lock:
        if _guarded_class is not None:
            return True
        try:
            from agent.memory_manager import MemoryManager
        except Exception:  # noqa: BLE001 - no Hermes memory here (tests, the dashboard)
            logger.debug("pluk_notify: no Hermes memory manager to fence", exc_info=True)
            return False
        found = {}
        for name in _WRAPPERS:
            method = getattr(MemoryManager, name, None)
            # A guard an earlier load of the plugin left behind wraps Hermes' own.
            while callable(method) and getattr(method, _GUARD_FLAG, False):
                method = getattr(method, "__wrapped__", None)
            if callable(method):
                found[name] = method
        missing = sorted(set(_WRAPPERS) - set(found))
        if missing:
            logger.warning("pluk_notify: Hermes' memory manager has no %s, so Pulse's turns may reach the memory "
                           "provider the way Hermes sends them", ", ".join(missing))
        if not found:
            return False
        guards = {name: _WRAPPERS[name](method) for name, method in found.items()}
        for name, guard in guards.items():
            on_duty.put_on(ON_DUTY, MemoryManager, name, guard)
        _guarded.update({name: (found[name], guard) for name, guard in guards.items()})
        _guarded_class = MemoryManager
        return True


def _install_review() -> bool:
    global _review_module, _review
    with _lock:
        if _review_module is not None:
            return True
        try:
            from agent import background_review
        except Exception:  # noqa: BLE001 - no Hermes agent here (tests)
            logger.debug("pluk_notify: no Hermes background review to fence", exc_info=True)
            return False
        own = getattr(background_review, "_run_review_in_thread", None)
        # A wrapper an earlier load of the plugin left behind wraps Hermes' own.
        while callable(own) and getattr(own, _REVIEW_FLAG, False):
            own = getattr(own, "__wrapped__", None)
        if not callable(own):
            logger.warning("pluk_notify: Hermes' background review has no _run_review_in_thread, so it may save "
                           "Pulse's turns into memory")
            return False
        wrapper = _run_review(own)
        on_duty.put_on(REVIEW_ON_DUTY, background_review, "_run_review_in_thread", wrapper)
        _review_module, _review = background_review, (own, wrapper)
        return True


def uninstall() -> None:
    """Takes this load's fences off duty (the plugin unloads): another load's take over, else Hermes' own methods go
    back (on_duty)."""
    global _guarded_class, _review_module, _review
    with _lock:
        manager_class, _guarded_class = _guarded_class, None
        for name, (own, guard) in _guarded.items():
            if manager_class is not None:
                on_duty.hand_back(ON_DUTY, manager_class, name, own, guard)
        _guarded.clear()
        module, wrapped = _review_module, _review
        _review_module, _review = None, None
        if module is not None and wrapped is not None:
            on_duty.hand_back(REVIEW_ON_DUTY, module, "_run_review_in_thread", *wrapped)
