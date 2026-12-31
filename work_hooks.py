"""Bot workstreams in Hermes' hooks, as Hermes Conduit's notifier plugin wires them (its __init__.py; MIT, (c) 2026
Hermes Conduit contributors). The modules are in pulse/ (work_tool.py and the rest, taken from Conduit).

A bot's Bot Chat (its chat titled "Bot Chat") coordinates work of its own: a real task goes to a hidden chat on the
bot's profile, a workstream (W1, W2...), while the Bot Chat stays free to talk; when one finishes, fails, waits on
the user or has something to show, the Bot Chat hears of it and tells the user. Off for every bot until
``hermes -p <bot> pluk-notify work on``.

- pre_llm_call: the Bot Chat's open work and what other chats still ask the user, as its turn's context; a
  workstream's turn start is recorded.
- work_way.py, the new way of working (per bot, off by default): the work_help and work_status tools, a finished
  workstream's result as a note in the Bot Chat (no turn), the capacity line and the findings other workstreams pass.
- pre_tool_call: the Bot Chat runs only what its bot's setting allows (fails closed once the bot has work), one chat
  drives the bot's screen at a time, a workstream's steps are journaled for restarts, and its question waits on the
  user.
- post_tool_call: a step's end, its time and what it returned.
- subagent_start / subagent_stop: a helper a workstream started keeps it working.
- on_session_end: a fork's or a turn's end frees the screen.
- transform_llm_output: work links written as the plugin writes them.
- hooks.py asks ``gate``: a workstream's turn sends no push (its Bot Chat's answer is the one push), and an approval
  or a question in a workstream is named by its ref (W3).
"""

from __future__ import annotations

import functools
import logging
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)

_work: Any = None
_way: Any = None
_forks: Any = None
_surface: Any = None
_is_child: Callable[[Any], bool] = lambda session_id: False


def _text(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _quietly(function: Any, *args: Any) -> None:
    try:
        function(*args)
    except Exception:  # noqa: BLE001 - a hook must never break the turn
        logger.debug("pluk_notify: a workstream hook failed", exc_info=True)


def _in_fork() -> bool:
    try:
        return bool(_forks is not None and _forks.inside())
    except Exception:  # noqa: BLE001
        return False


class Gate:
    """What hooks.py asks about a turn, an approval or a question."""

    def turn_ended(self, session_id: str, response: Any) -> bool:
        """Whether the turn was a workstream's: it tells its Bot Chat, whose answer is the one push."""
        if _work is None or _in_fork():
            return False
        try:
            return bool(_work.turn_ended(session_id, response))
        except Exception:  # noqa: BLE001
            logger.warning("pluk_notify: couldn't record a workstream's turn", exc_info=True)
            return False

    def is_workstream(self, session_id: str) -> bool:
        """Whether this chat is a workstream's (missions.py leaves it to its own coordinator)."""
        try:
            return _work is not None and bool(_work.is_workstream(session_id))
        except Exception:  # noqa: BLE001
            return False

    def turn_finished(self, session_id: str, kwargs: dict[str, Any]) -> bool:
        """Settles a workstream's turn (its reply, or failed) and tells its Bot Chat; True for a workstream's,
        which sends no push of its own."""
        if _work is None or _in_fork():
            return False
        _quietly(_work.forget_update_turn, kwargs.get("turn_id"))
        try:
            return bool(_work.turn_finished(session_id, failed=kwargs.get("failed") is True,
                                            interrupted=bool(kwargs.get("interrupted"))))
        except Exception:  # noqa: BLE001
            logger.debug("pluk_notify: couldn't settle the workstream's turn", exc_info=True)
            return False

    def wait_title(self, session_id: str) -> str:
        """A coordinated workstream's approval or question is named by its ref ("W3 · ..."); "" otherwise."""
        if _work is None or not session_id:
            return ""
        try:
            return _text(_work.wait_title(session_id))
        except Exception:  # noqa: BLE001
            return ""

    def needs_you(self, session_id: str, description: Any, question: bool = False) -> None:
        if _work is not None and session_id and not _in_fork():
            _quietly(functools.partial(_work.needs_you, question=question), session_id, description)

    def wait_pushed(self, session_id: str) -> None:
        """Its push went: the Bot Chat's answer to the wait needs none."""
        if _work is not None and session_id:
            _quietly(_work.wait_pushed, session_id)

    def answered(self, session_id: str) -> None:
        if _work is not None and session_id and not _in_fork():
            _quietly(_work.answered, session_id)


gate = Gate()


def pre_llm_call(**kwargs: Any) -> Optional[dict[str, str]]:
    if _work is None:
        return None
    session_id = _text(kwargs.get("session_id"))
    child = _is_child(session_id)
    if not _in_fork() and _surface is not None:
        _quietly(_surface.start_turn, session_id, kwargs.get("user_message"))
    if child:
        return None
    turn_id, message = kwargs.get("turn_id"), kwargs.get("user_message")
    # The ask a Bot Chat's quick steps hand on to a workstream; a work update of waits only; which work an update
    # is about.
    _quietly(_work.note_turn_ask, session_id, turn_id, message)
    _quietly(_work.note_wait_wake, session_id, turn_id, message)
    _quietly(_work.note_update_turn, session_id, turn_id, message)
    if not _in_fork():
        _quietly(_work.turn_started, session_id)
    notes = []
    for step in (lambda: _work.digest(session_id),
                 lambda: _work.asked_note(session_id, _surface is not None and _surface.turn_entry(session_id) == "spoken"),
                 # The new way of working (work_way.py): the bot's capacity in its Bot Chat, other workstreams' findings
                 lambda: _way.capacity_note(_work, session_id) if _way is not None else None,
                 lambda: _way.findings_note(_work, session_id) if _way is not None else None):
        try:
            note = step()
        except Exception:  # noqa: BLE001
            logger.debug("pluk_notify: a work note failed", exc_info=True)
            note = None
        if note:
            notes.append(note)
    return {"context": "\n\n".join(notes)} if notes else None


def _chat_and_turn(kwargs: dict[str, Any]) -> dict[str, Any]:
    # A tool an execute_code script calls comes with no session id, only the script's task: it is that script's chat.
    session_id, turn_id = _work.code_chat(kwargs.get("session_id"), kwargs.get("turn_id"), kwargs.get("task_id"))
    if session_id != kwargs.get("session_id") or turn_id != kwargs.get("turn_id"):
        kwargs = {**kwargs, "session_id": session_id, "turn_id": turn_id}
    return kwargs


def pre_tool_call(**kwargs: Any) -> Optional[dict[str, str]]:
    if _work is None:
        return None
    kwargs = _chat_and_turn(kwargs)
    session_id = _text(kwargs.get("session_id"))
    child = _is_child(kwargs.get("session_id"))
    if child and not _in_fork():
        # A delegated child drives the bot's screen as its parent does.
        return _work.screen_block(session_id, kwargs.get("tool_name"), kwargs.get("args"))
    # A coordinator Bot Chat, and a fork of it, runs only what its bot's setting allows. Fails closed once the bot
    # has a registry.
    try:
        block = _work.tool_block(session_id, kwargs.get("tool_name"), kwargs.get("args"), turn_id=kwargs.get("turn_id"),
                                 task_id=kwargs.get("task_id"), tool_call_id=kwargs.get("tool_call_id"))
    except Exception:  # noqa: BLE001
        logger.warning("pluk_notify: couldn't check the coordinator's setting", exc_info=True)
        block = {"action": "block", "message": _work.CHECK_FAILED} if _work.has_registry() else None
    if block is not None:
        return block
    # One of the bot's chats drives its screen at a time. Fails open.
    block = _work.screen_block(session_id, kwargs.get("tool_name"), kwargs.get("args"))
    if block is not None:
        _quietly(_work.give_back_steps)  # a call that didn't run takes no quick step
        return block
    if child:
        return None
    # A workstream's steps are journaled for restarts.
    _quietly(functools.partial(_work.step_started, session_id, kwargs.get("tool_name"), kwargs.get("args"),
                               turn_id=kwargs.get("turn_id"), tool_call_id=kwargs.get("tool_call_id")))
    if kwargs.get("tool_name") == "clarify":
        # A workstream's question waits on the user too.
        gate.needs_you(session_id, "a question", question=True)
    return None


def post_tool_call(**kwargs: Any) -> None:
    if _work is None:
        return
    try:
        kwargs = _chat_and_turn(kwargs)
    except Exception:  # noqa: BLE001
        return
    session_id = _text(kwargs.get("session_id"))
    _quietly(_work.code_ended, kwargs.get("tool_name"), kwargs.get("task_id"), kwargs.get("args"))
    # A Bot Chat's quick step, a fork's too: its running time and what it returned.
    _quietly(_work.step_ran, session_id, kwargs.get("turn_id"), kwargs.get("tool_name"), kwargs.get("tool_call_id"),
             kwargs.get("result"))
    if not _in_fork():
        if kwargs.get("tool_name") == "clarify":
            _quietly(_work.answered, session_id)
        _quietly(_work.card_shown, session_id, kwargs.get("tool_name"), kwargs.get("args"), kwargs.get("result"))
        _quietly(functools.partial(_work.step_ended, session_id, kwargs.get("tool_name"),
                                   tool_call_id=kwargs.get("tool_call_id"), status=kwargs.get("status"),
                                   error_type=kwargs.get("error_type")))


def subagent_start(**kwargs: Any) -> None:
    # One a workstream started keeps it working past its own turn's end.
    _quietly(_work.agent_started, _text(kwargs.get("child_session_id")), _text(kwargs.get("parent_session_id")),
             _text(kwargs.get("child_subagent_id")))


def subagent_stop(**kwargs: Any) -> None:
    _quietly(_work.agent_stopped, _text(kwargs.get("child_session_id")), _text(kwargs.get("parent_session_id")))


def on_session_end(**kwargs: Any) -> None:
    if _work is None:
        return
    session_id = _text(kwargs.get("session_id"))
    if _in_fork():
        _quietly(_work.fork_ended, session_id)
        return
    if _is_child(session_id):
        return
    # Its turn is over: the screen is free for the bot's other chats.
    _quietly(_work.screen_turn_ended, session_id)


def transform_llm_output(**kwargs: Any) -> Optional[str]:
    """A reply with its work links as the plugin writes them; None leaves it as it is."""
    text = kwargs.get("response_text")
    if _work is None or not isinstance(text, str) or not text:
        return None
    try:
        return _work.mend_links(text)
    except Exception:  # noqa: BLE001
        logger.debug("pluk_notify: couldn't check a reply's work links", exc_info=True)
        return None


HOOKS = (("pre_llm_call", pre_llm_call), ("pre_tool_call", pre_tool_call), ("post_tool_call", post_tool_call),
         ("subagent_start", subagent_start), ("subagent_stop", subagent_stop), ("on_session_end", on_session_end),
         ("transform_llm_output", transform_llm_output))


def register(ctx: Any, *, is_child: Callable[[Any], bool]) -> bool:
    """Registers the work tools (shown only for a bot whose workstreams are on) and their hooks; False when this
    Hermes lacks what they need. The hooks run for every bot: they do nothing for one without work."""
    global _work, _forks, _surface, _is_child, _way
    try:
        from .pulse import forks, turn_surface, work_tool
    except Exception:  # noqa: BLE001
        logger.info("pluk_notify: bot workstreams are not available on this Hermes", exc_info=True)
        return False
    _is_child = is_child
    try:
        forks.install()
    except Exception:  # noqa: BLE001 - without fork marks, a fork's turn is read as its chat's
        logger.info("pluk_notify: Hermes' forks could not be marked", exc_info=True)
    _work, _forks, _surface = work_tool, forks, turn_surface
    try:
        work_tool.register(ctx, is_child=is_child)
    except Exception:  # noqa: BLE001
        logger.warning("pluk_notify: bot workstreams did not start", exc_info=True)
        _work = None
        return False
    try:
        from . import work_way

        work_way.register(ctx, work_tool)
        _way = work_way
    except Exception:  # noqa: BLE001 - the workstreams run as before without it
        logger.info("pluk_notify: the new way of working is not available", exc_info=True)
        _way = None
    for name, function in HOOKS:
        try:
            ctx.register_hook(name, function)
        except Exception:  # noqa: BLE001 - an older Hermes without this hook
            logger.info("pluk_notify: this Hermes has no %s hook for workstreams", name)
    return True


def unload() -> None:
    global _work, _way
    try:
        if _way is not None and _work is not None:
            _way.uninstall(_work)
    except Exception:  # noqa: BLE001
        pass
    _way = None
    try:
        if _work is not None:
            _work.stop()
    except Exception:  # noqa: BLE001
        pass
    try:
        if _forks is not None:
            _forks.uninstall()
    except Exception:  # noqa: BLE001
        pass
    _work = None
