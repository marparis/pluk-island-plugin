"""pluk_notify: push notifications from Hermes to the PLUK Island Android app.

It listens to Hermes through its plugin hooks and sends, through the user's
own Firebase project, a sealed message the phone alone can read. It opens no
port and has no relay: the only traffic is outgoing HTTPS to Google.

Built from the parts of hermes-conduit-notifier that fit (MIT, (c) 2026
Hermes Conduit contributors; see LICENSE-CONDUIT): how the hooks are read,
the cleaned text, the sealing, the waiting list. Each module says what it
took.
"""

from __future__ import annotations

import logging
import threading
import time
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_hooks: Any = None
_registered_profile = "default"
_titles: dict[tuple[str, str], tuple[float, str]] = {}
_titles_lock = threading.Lock()
TITLE_CACHE_S = 30.0

HOOKS = ("pre_tool_call", "post_llm_call", "on_session_end", "pre_approval_request", "post_approval_response",
         "on_human_input_request", "on_human_input_resolved", "subagent_start", "post_tool_call", "api_request_error",
         "on_session_prompt", "on_session_prompt_settled")
# Heard only to know that a turn runs in this process, so the plugin never restarts a service in the middle of one
# (updater.py). A Hermes without them is fine: the hooks above say it too.
ACTIVITY_HOOKS = ("on_session_start", "pre_llm_call", "pre_api_request", "agent_loop_stopped")


def _profile() -> str:
    """The profile whose turn runs now: one process can serve several."""
    try:
        from hermes_cli.profiles import get_active_profile_name

        name = get_active_profile_name()
        if isinstance(name, str) and name:
            return name
    except Exception:  # noqa: BLE001
        pass
    return _registered_profile


def _read_title(home: Any, key: str) -> Any:
    """The stored title of session `key` in the profile at `home`, through whichever door this Hermes has.

    Since Hermes' storage split (its canary of 2026-11-18, in 0.23.3) sessions sit behind the storage interface
    (``persistence_assembly``) and ``hermes_state.SessionDB`` is a stand-in without ``get_session_title``, removed in
    v0.27.0; an older Hermes has only ``SessionDB``. Read as hermes-conduit-notifier's hermes_store.py reads it (MIT,
    see LICENSE-CONDUIT): a read-only reader handle pinned to the profile's folder."""
    import importlib
    from pathlib import Path

    try:
        assembly = importlib.import_module("persistence_assembly")
    except ImportError:
        assembly = None
    opener = getattr(assembly, "open_persistence_reader", None)
    if callable(opener):
        with opener(Path(home)) as store:
            getter = getattr(store.sessions, "get_title", None)
            if callable(getter):
                return getter(key)
            record = store.sessions.get(key)
            return None if record is None else (record.as_session_row() or {}).get("title")
    from hermes_state import SessionDB

    db = SessionDB(db_path=Path(home) / "state.db")
    try:
        getter = getattr(db, "get_session_title", None)
        return getter(key) if getter else None
    finally:
        closer = getattr(db, "close", None)
        if closer:
            closer()


def _session_title(key: str) -> str:
    """The session's title, or "". The path is pinned to the profile's own store, since a hook can run off the
    turn's thread (as hermes-conduit-notifier's session_titles.py does). Never raises."""
    if not key:
        return ""
    try:
        from hermes_constants import get_hermes_home

        home = get_hermes_home()
        entry = (str(home), key)
        now = time.monotonic()
        with _titles_lock:
            hit = _titles.get(entry)
            if hit and now - hit[0] < TITLE_CACHE_S:
                return hit[1]
        value = _read_title(home, key)
        value = value.strip() if isinstance(value, str) else ""
        if value:
            with _titles_lock:
                _titles[entry] = (time.monotonic(), value)
                while len(_titles) > 256:
                    del _titles[next(iter(_titles))]
        return value
    except Exception:  # noqa: BLE001 - a notification must never break the turn
        logger.debug("pluk_notify: no title for a session", exc_info=True)
        return ""


def _quiet(name: str, function: Any) -> Any:
    """A hook must never break a turn, whatever happens here."""
    def call(**kwargs: Any) -> None:
        try:
            from . import updater

            updater.note_hook(name, kwargs.get("session_id"))
            # any sign of life of a session cancels the "failed" its last failed model call would send (hooks.py)
            if name != "api_request_error" and _hooks is not None:
                _hooks.alive(kwargs.get("session_id"))
            if function is not None:
                function(**kwargs)
        except Exception:  # noqa: BLE001
            logger.warning("pluk_notify: the %s hook failed", name, exc_info=True)
        return None

    return call


def _post_api_request(**kwargs: Any) -> None:
    """Each model call's tokens and writing time, added to its turn's (reply_speed.py, after Hermes Conduit's notifier,
    MIT): the apps show how fast a reply was written when the user turns it on. Never breaks the turn."""
    try:
        from hermes_constants import get_hermes_home

        from . import reply_speed

        reply_speed.ReplySpeedStore(get_hermes_home()).add_call(
            kwargs.get("session_id"), kwargs.get("turn_id"), kwargs.get("started_at"), kwargs.get("ended_at"),
            kwargs.get("first_chunk_at"), kwargs.get("usage"))
    except Exception:  # noqa: BLE001 - a hook must never break the turn
        logger.debug("pluk_notify: no reply speed for this call", exc_info=True)


def register(ctx: Any) -> None:
    global _hooks, _registered_profile
    from . import delivery
    from .hooks import Hooks

    try:
        _registered_profile = ctx.profile_name or "default"
    except Exception:  # noqa: BLE001
        _registered_profile = "default"
    # The Dashboard's password sign-in gets a fixed signing key once, so a restart no longer signs the apps out
    # (signin_key.py): nothing to type on the server.
    try:
        from hermes_constants import get_process_hermes_home

        from . import signin_key

        signin_key.ensure(Path(get_process_hermes_home()))
    except Exception:  # noqa: BLE001 - the notifications do not depend on it
        logger.warning("pluk_notify: the Dashboard's signing key was not checked")
    # Turn notes the user never sees (turn_notes.py): "answer in short sentences" for a spoken message, kept out of it
    try:
        from . import turn_notes

        turn_notes.register(ctx)
    except Exception:  # noqa: BLE001 - the notifications do not depend on it
        logger.warning("pluk_notify: turn notes were not registered")
    # Pulse, taken from Hermes Conduit (pulse/, pulse_hooks.py): off unless turned on in the apps
    from . import pulse_hooks

    pulse_on = pulse_hooks.register(ctx)
    if pulse_on:
        # Pulse's own turns stay out of Hermes' memory: the memory provider and the background review that writes
        # MEMORY.md and USER.md (pulse/memory_fence.py, taken from Hermes Conduit, MIT)
        try:
            from .pulse import memory_fence

            memory_fence.install()
        except Exception:  # noqa: BLE001 - the notifications do not depend on it
            logger.warning("pluk_notify: Pulse's memory fence did not go on", exc_info=True)
    # The injection guard (guard.py, after Dictator's idea): its own hooks, since a block must reach Hermes
    try:
        from . import guard

        guard.register(ctx)
    except Exception:  # noqa: BLE001 - the notifications do not depend on it
        logger.warning("pluk_notify: the injection guard did not start", exc_info=True)
    # Asking before a bot hands work to another (handoffs.py, off until the user turns it on in the app)
    try:
        from . import handoffs

        handoffs.register(ctx)
    except Exception:  # noqa: BLE001
        logger.warning("pluk_notify: the hand-off question did not start", exc_info=True)
    from . import push_place

    def _at_computer() -> bool:
        from . import in_use
        from .store import data_dir

        return in_use.in_use(data_dir())

    # Bot workstreams (work_hooks.py, taken from Hermes Conduit, MIT): their tools and hooks; off for every bot until
    # `hermes -p <bot> pluk-notify work on`, so they cost nothing for a bot without work.
    from . import work_hooks

    work_on = False
    try:
        work_on = work_hooks.register(ctx, is_child=lambda session_id: _hooks is not None and _hooks._is_child(str(session_id or "")))
    except Exception:  # noqa: BLE001 - the notifications do not depend on it
        logger.warning("pluk_notify: bot workstreams were not registered", exc_info=True)
    _hooks = Hooks(enqueue=delivery.enqueue, profile=_profile, title=_session_title,
                   gate=pulse_hooks.gate if pulse_on else None, work=work_hooks.gate if work_on else None, in_use=_at_computer,
                   place=push_place.place, root=push_place.chat_root)
    if pulse_on:
        # "@pulse, remind me Friday…": the user adds to Pulse from any chat (pulse/pulse_asks.py, taken from Conduit)
        try:
            from .pulse import pulse_asks

            hooks = _hooks
            pulse_asks.register(ctx, is_child=lambda session_id: hooks._is_child(str(session_id or "")))
        except Exception:  # noqa: BLE001 - the notifications do not depend on it
            logger.warning("pluk_notify: the Add to Pulse tool was not registered", exc_info=True)
    # "Let Hermes change PLUK's settings" (pluk_settings.py): hidden until the user picks Ask or Small changes
    try:
        from . import pluk_settings

        settings_hooks = _hooks
        pluk_settings.register(ctx, is_child=lambda session_id: settings_hooks._is_child(str(session_id or "")))
    except Exception:  # noqa: BLE001 - the notifications do not depend on it
        logger.warning("pluk_notify: the settings tool was not registered", exc_info=True)
    # Question forms (question_forms.py): an agent asks, the user answers later from the phone
    try:
        from . import question_forms

        question_forms.register(ctx, delivery.enqueue)
    except Exception:  # noqa: BLE001 - the notifications do not depend on it
        logger.warning("pluk_notify: the question form tool was not registered", exc_info=True)
    for name in HOOKS:
        try:
            ctx.register_hook(name, _quiet(name, getattr(_hooks, name)))
        except Exception:  # noqa: BLE001 - an older Hermes without this hook: the others still work
            logger.info("pluk_notify: this Hermes has no %s hook", name)
    try:
        ctx.register_hook("post_api_request", _quiet("post_api_request", _post_api_request))
    except Exception:  # noqa: BLE001 - an older Hermes without this hook: no reply speed, nothing else changes
        logger.info("pluk_notify: this Hermes has no post_api_request hook")
    for name in ACTIVITY_HOOKS:
        try:
            ctx.register_hook(name, _quiet(name, None))
        except Exception:  # noqa: BLE001
            pass
    try:
        from . import updater

        updater.start_watch()
    except Exception:  # noqa: BLE001 - the notifications do not depend on the plugin updating itself
        logger.info("pluk_notify: the update watch did not start", exc_info=True)
    try:
        # Answers keep going when the app leaves the screen: Hermes' own setting, set once (reply_grace.py).
        from . import reply_grace

        reply_grace.start()
    except Exception:  # noqa: BLE001
        logger.info("pluk_notify: the answers' grace was not checked", exc_info=True)
    _register_call_tool(ctx)
    _register_progress_tool(ctx)
    # The messages of the conversations the user allows, for the one agent chosen (matrix_agent.py)
    try:
        from . import matrix_agent

        matrix_agent.register(ctx)
    except Exception:  # noqa: BLE001
        logger.warning("pluk_notify: the messages tools were not registered", exc_info=True)
    # Boards of cards in the chat (show_cards.py, Conduit's cards): the agent's pluk_show tool, the reply's text for others
    try:
        from . import show_cards

        show_cards.register(ctx)
    except Exception:  # noqa: BLE001 - the notifications do not depend on it
        logger.warning("pluk_notify: the pluk_show tool was not registered")
    # The user's task list (todos.py): the agent's pluk_todo tool, and the reminders the server sends at their time
    try:
        from . import todos

        todos.register(ctx)
        todos.start_watch(delivery.enqueue)
    except Exception:  # noqa: BLE001 - the notifications do not depend on it
        logger.warning("pluk_notify: the task list did not start", exc_info=True)
    # The agent uses the phone (phone_access.py): its phone_* tools, seen only once the user gave this agent a right
    try:
        from . import phone_access

        phone_access.register(ctx)
    except Exception:  # noqa: BLE001 - the notifications do not depend on it
        logger.warning("pluk_notify: the phone tools were not registered", exc_info=True)
    # Goals with checkpoints (goals.py): the agent's pluk_goal tool
    try:
        from . import goals

        goals.register(ctx)
    except Exception:  # noqa: BLE001 - the notifications do not depend on it
        logger.warning("pluk_notify: the goals tool was not registered")
    # Missions (missions.py): an agent comes back by itself to check its work and finish it
    try:
        from . import missions

        mission_hooks = _hooks

        def _followed_elsewhere(session_id: str, turn_id: Any) -> bool:
            if mission_hooks._is_child(session_id) or mission_hooks._pulse_turn(session_id, turn_id):
                return True
            return work_on and (work_hooks._in_fork() or work_hooks.gate.is_workstream(session_id))

        missions.register(ctx, _followed_elsewhere)
    except Exception:  # noqa: BLE001 - the notifications do not depend on it
        logger.warning("pluk_notify: the missions' follow-up did not start", exc_info=True)
    # The agent on one of the user's PCs (pc_work.py): the one agent the user chose gives it work and gets the result
    try:
        from . import pc_work

        pc_work.register(ctx)
    except Exception:  # noqa: BLE001 - the notifications do not depend on it
        logger.warning("pluk_notify: the PC agent's tool was not registered", exc_info=True)
    # A reminder before each calendar event, sent by the server (event_reminders.py): it reads nothing until turned on
    try:
        from . import event_reminders

        event_reminders.start_watch(delivery.enqueue)
    except Exception:  # noqa: BLE001 - the notifications do not depend on it
        logger.warning("pluk_notify: the event reminders did not start")
    # The calls set for later (timed_calls.py): one look at a small file every few seconds, the server rings
    try:
        from . import timed_calls

        timed_calls.start_watch(delivery.enqueue)
    except Exception:  # noqa: BLE001 - the notifications do not depend on it
        logger.warning("pluk_notify: the timed calls did not start")
    # The agent's few lines on the home screen (widget_note.py): its pluk_widget tool, a quiet push to the phones
    try:
        from . import widget_note

        widget_note.register(ctx, delivery.enqueue)
    except Exception:  # noqa: BLE001 - the notifications do not depend on it
        logger.warning("pluk_notify: the agent's note tool was not registered")
    try:
        # A scheduled job delivered to a Bot Chat just shows its report there, no turn (cron_bot_chat.py, after Conduit)
        from . import cron_bot_chat

        cron_bot_chat.install()
    except Exception:  # noqa: BLE001 - Hermes' own delivery stays
        logger.info("pluk_notify: cron reports keep Hermes' own Bot Chat delivery", exc_info=True)
    try:
        # A script-only job's output goes to « Reçus » too (cron_received.py): Hermes' Inbox cannot take it
        from . import cron_received

        cron_received.install(_profile)
    except Exception:  # noqa: BLE001 - Hermes' own delivery stays
        logger.info("pluk_notify: script jobs' output is not filed in the Inbox", exc_info=True)
    if hasattr(ctx, "on_unload"):
        try:
            ctx.on_unload(_unload)
        except Exception:  # noqa: BLE001
            pass
    try:
        from .cli import dispatch, register_cli

        ctx.register_cli_command(
            name="pluk-notify",
            help="PLUK Island notifications: status, test, paired devices",
            setup_fn=register_cli,
            handler_fn=dispatch,
            description="Shows whether PLUK Island's notifications are set up, sends a test, lists and removes paired devices.",
        )
    except Exception:  # noqa: BLE001 - the notifications do not depend on the command
        logger.info("pluk_notify: the CLI command was not registered", exc_info=True)


CALL_TOOL = "pluk_call_user"
CALL_SCHEMA: dict[str, Any] = {
    "name": CALL_TOOL,
    "description": (
        "Ring the user's phone through PLUK Island: it rings when this turn ends, and opens this conversation. "
        "Use it only when the user asked to be called or rung about what this turn does (\"call me when it is done\"), "
        "or for news they would want at once and that cannot wait for them to look. Never for a routine update. "
        "Finish the work first and end the turn with the result as your reply: the call opens on it. "
        "Refused when the user has not allowed calls, and when you rang them less than two minutes ago. "
        "To ring later instead (\"call me at 16:54\", \"call me in 20 minutes\"), give `at` or `in_minutes`: the phone "
        "then rings at that moment, even long after this turn; say in your reply when you will call."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "reason": {
                "type": "string",
                "description": "One short sentence: why you call, and the news (for example \"The deploy finished, and two tests failed.\"). Up to 200 characters.",
            },
            "at": {
                "type": "string",
                "description": "Ring at this time on the user's own clock, within the next 24 hours: \"16:54\". Leave out to ring when this turn ends.",
            },
            "in_minutes": {
                "type": "integer",
                "description": "Ring in this many minutes (1 to 1440), instead of `at`.",
            },
        },
        "required": ["reason"],
    },
}


def _call_handler(args: Any, session_id: Any = None, **_: Any) -> str:
    import json

    try:
        if _hooks is None:
            raise RuntimeError("not registered")
        given = args if isinstance(args, dict) else {}
        answer = _hooks.ask_call(session_id, given.get("reason"), given.get("at"), given.get("in_minutes"))
    except Exception:  # noqa: BLE001 - a tool must never raise
        logger.warning("pluk_notify: the call tool failed", exc_info=True)
        answer = {"ok": False, "error": "unavailable", "note": "The call could not be set up. Tell the user in your reply instead."}
    return json.dumps(answer, ensure_ascii=False)


def _calls_allowed() -> bool:
    """Whether the tool is offered to the model at all: only once the user turned calls on in the app. Hermes reads
    this when a session's tools are built, so a change shows in new sessions (or after the gateway restarts)."""
    try:
        from .store import Store

        return Store().settings()["calls"]
    except Exception:  # noqa: BLE001
        return False


def _register_call_tool(ctx: Any) -> None:
    if not hasattr(ctx, "register_tool"):
        return
    # Always offered, calls on or off: "call me" then reaches the tool, which answers that calls are off and where to turn
    # them on. Hidden while calls were off, an agent that was asked to call had nothing to call with and said nothing
    # (hermes-conduit-notifier met the same and changed the same way, plugin 0.134.9).
    tool = {"name": CALL_TOOL, "toolset": "pluk", "schema": CALL_SCHEMA, "handler": _call_handler}
    try:
        try:
            ctx.register_tool(**tool, description=CALL_SCHEMA["description"], emoji="\U0001F4DE")
        except TypeError:  # a Hermes without the display fields
            ctx.register_tool(**tool)
    except Exception:  # noqa: BLE001 - the notifications do not depend on the tool
        logger.info("pluk_notify: the call tool was not registered", exc_info=True)


def _register_progress_tool(ctx: Any) -> None:
    """The agent's "only a progress update" (progress_only.py, after Hermes Conduit's progress_only; MIT)."""
    if not hasattr(ctx, "register_tool"):
        return
    from . import progress_only

    tool = {"name": progress_only.TOOL, "toolset": "pluk", "schema": progress_only.SCHEMA, "handler": progress_only.handler}
    try:
        try:
            ctx.register_tool(**tool, description=progress_only.SCHEMA["description"], emoji="\u23f3")
        except TypeError:  # a Hermes without the display fields
            ctx.register_tool(**tool)
    except Exception:  # noqa: BLE001 - the notifications do not depend on the tool
        logger.info("pluk_notify: the progress-only tool was not registered", exc_info=True)


def _unload() -> None:
    from . import cron_bot_chat, cron_received, delivery, work_hooks

    cron_bot_chat.uninstall()
    cron_received.uninstall()
    work_hooks.unload()
    try:
        from . import timed_calls

        timed_calls.stop_watch()
        from . import missions

        missions.stop_watch()
    except Exception:  # noqa: BLE001
        pass
    try:
        from . import todos

        todos.stop_watch()
    except Exception:  # noqa: BLE001
        pass

    if _hooks is not None:
        _hooks.unload()
    delivery.stop()
    from . import pulse_hooks

    pulse_hooks.unload()
    try:
        from .pulse import memory_fence

        memory_fence.uninstall()
    except Exception:  # noqa: BLE001
        pass
