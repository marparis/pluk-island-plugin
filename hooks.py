"""What Hermes tells the plugin, and what the phone hears of it.

The rules come from hermes-conduit-notifier's __init__.py (MIT, (c) 2026
Hermes Conduit contributors): one notification per turn, held until Hermes
says how the turn ended, so a failed turn sends its failure and not a reply;
nothing for a delegated child's own turns; nothing for the [SILENT] sentinel
or for a script's one-shot run; a wait kept in a list until Hermes says it
ended.

Hooks run on Hermes' threads, sometimes on a worker thread of the hook
dispatcher, so nothing here relies on the calling thread. A hook never
raises and never waits for the network.
"""

from __future__ import annotations

import contextvars
import logging
import threading
import time
import uuid
from typing import Any, Callable

from . import events, handoffs, missions, received, unasked, watches, goals
from .store import Store

logger = logging.getLogger(__name__)


def _short(session_id: Any) -> str:
    """A session in a log line: a short hash, never the id itself."""
    import hashlib

    return hashlib.sha256(str(session_id or "").encode("utf-8")).hexdigest()[:8]

# How long a reply waits for Hermes to say how its turn ended before it goes anyway.
READY_GRACE_S = 60.0
# "The agent is at work" is told at most this often for one session: enough to follow, never a stream.
PROGRESS_EVERY_S = 25.0
# While a turn works with nothing new to say (a long tool), "at work" is told again every 45 s, so the phone can take its
# line off by itself 2 min after the last word: a server that died leaves no line saying an agent works. It stops once the
# session's hooks were silent for 600 s, when Hermes' own watchdog ends the turn (agent/turn_liveness.py). The idea and the
# beat come from Redde (goosehouse-llc/redde).
HEARTBEAT_S = 45.0
HEARTBEAT_SILENCE_S = 600.0
# Two calls are never closer than this (Conduit's rule against being pestered).
CALL_GAP_S = 120.0
# The gap is this short when the user picked up the last call (after Redde): they are there and listening
ANSWERED_CALL_GAP_S = 60.0
# At most this many calls a day, all agents together (after Redde)
CALLS_PER_DAY = 20
# The two hooks that describe one approval fire back to back.
PAIRING_WINDOW_S = 5.0
CLARIFY_ARGS_S = 120.0
MAX_TRACKED = 2000
# A model call that failed: how long the plugin waits for any sign of life before it says the turn failed. Hermes may
# retry the call, or wait out a rate limit, and a turn it gives up on does not always end with on_session_end (the idea
# and the delays come from Redde, goosehouse-llc/redde).
FAILED_AFTER_S = 20.0
FAILED_RETRIED_AFTER_S = 150.0
FAILED_RATE_LIMITED_AFTER_S = 660.0
# A turn of a script, a one-shot or a Kanban worker is not a conversation (Conduit's AUTOMATION_SOURCES).
AUTOMATION_SOURCES = frozenset({"tool", "oneshot", "kanban"})
# The user is at that very terminal: a push would only repeat what the screen shows.
LOCAL_PLATFORMS = frozenset({"cli"})
# A password or a secret asked at the terminal is answered there: the user is at it.
SECRET_LOCAL_PLATFORMS = frozenset({"cli", "tui"})
# What Hermes asks the user to type, by the name it gives the wait (on_human_input_request's kind, or the gateway's
# prompt kind in on_session_prompt), and the word the app knows it by (events.SECRET_NEEDS).
SECRET_KINDS = {"sudo": "sudo", "secret": "secret", "vault.unlock_prompt": "unlock", "vault.code": "code",
                "vault.save_login": "login"}
# Hermes may name one wait in both hooks: the second within this time is the same one.
SECRET_TWIN_S = 30.0


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


class Hooks:
    def __init__(
        self,
        *,
        enqueue: Callable[[dict[str, Any]], Any],
        store: Callable[[], Store] = Store,
        profile: Callable[[], str] = lambda: "default",
        title: Callable[[str], str] = lambda key: "",
        later: Callable[[float, Callable[[], None]], Any] | None = None,
        clock: Callable[[], float] = time.time,
        gate: Any = None,
        work: Any = None,
        in_use: Callable[[], bool] = lambda: False,
        place: Callable[[str], str] = lambda session_id: "",
        root: Callable[[str], str] = lambda session_id: "",
        waits: Callable[[], dict[str, int]] | None = None,
    ):
        self._enqueue = enqueue
        self._store = store
        self._profile = profile
        self._title = title
        self._later = later or self._timer
        self._clock = clock
        # Pulse (pulse_hooks.Gate): whether a turn is one of Pulse's own, and what its push says
        self._gate = gate
        # Bot workstreams (work_hooks.Gate): a workstream's turn sends no push, its waits are named by their ref
        self._work = work
        # The user is at the computer, in the Island or the Cockpit (in_use.py, after Conduit): a chat's reply stays there
        self._in_use = in_use
        # Where a reply's chat lives, and the chat it continues after a compression (push_place.py, after Conduit)
        self._place_of = place
        self._root_of = root
        # How long Hermes waits for an approval and a question (delivery.waits: its config)
        if waits is None:
            from .delivery import waits as read_waits

            waits = read_waits
        self._waits = waits
        # The agent's own "this turn is only a progress update" (progress_only.py, after Conduit): no ready push for it
        from .progress_only import ProgressOnly

        self.progress_only = ProgressOnly()
        self._lock = threading.Lock()
        self._children: dict[str, None] = {}
        self._clarify_args: dict[str, tuple[float, list[dict[str, Any]]]] = {}
        self._human: dict[str, tuple[float, str, str, str]] = {}  # session key -> (when, Hermes' id, session id, platform)
        self._secrets: dict[tuple[str, str], float] = {}  # (session, what is asked) -> when it was told
        self._progress: dict[str, float] = {}  # session id -> when "at work" was last told
        self._since: dict[str, float] = {}  # session id -> when its turn was first told "at work"
        self._whose: dict[str, tuple[str, str]] = {}  # session id -> (profile, title) of the turn told "at work"
        self._asking: dict[str, tuple[str, str, str]] = {}  # session id -> (what it waits for, its words, request id)
        self._ready: dict[tuple[str, str], tuple[dict[str, Any], Any]] = {}
        self._failing: dict[str, Any] = {}  # session id -> the timer of a failed model call, until a sign of life
        self._beats: dict[str, tuple[Any, str, str]] = {}  # session id -> (heartbeat timer, tool, platform) while at work
        # session id -> (done, total, the item under way): the agent's own to-do list, for the phone's live line (after Redde)
        self._plans: dict[str, tuple[int, int, str]] = {}
        self._heard: dict[str, float] = {}  # session id -> when one of its hooks was last heard

    @staticmethod
    def _timer(delay: float, work: Callable[[], None]) -> Any:
        # in the turn's own context: Hermes' one gateway serves every profile, and a bare thread is always the first one
        timer = threading.Timer(delay, contextvars.copy_context().run, args=(work,))
        timer.daemon = True
        timer.start()
        return timer

    def unload(self) -> None:
        with self._lock:
            pending, self._ready = list(self._ready.values()), {}
            failing, self._failing = list(self._failing.values()), {}
            failing += [beat[0] for beat in self._beats.values()]
            self._beats = {}
        for _, timer in pending:
            _cancel(timer)
        for timer in failing:
            _cancel(timer)

    # ------------------------------------------------------------ who is asking

    def _is_child(self, session_id: str) -> bool:
        try:
            from agent.delegation_context import is_delegated_child_context

            if is_delegated_child_context():
                return True
        except Exception:  # noqa: BLE001 - an older Hermes: the ids below answer
            pass
        with self._lock:
            return bool(session_id) and session_id in self._children

    def subagent_start(self, **kwargs: Any) -> None:
        child = _text(kwargs.get("child_session_id"))
        if child:
            with self._lock:
                self._children[child] = None
                while len(self._children) > MAX_TRACKED:
                    del self._children[next(iter(self._children))]

    @staticmethod
    def _automation(platform: Any) -> bool:
        try:
            from gateway.session_finite import finite_turn_required

            if finite_turn_required() is True:
                return True
        except Exception:  # noqa: BLE001
            pass
        try:
            from agent.session_source import session_source_for

            source = session_source_for(platform if isinstance(platform, str) and platform else None)
        except Exception:  # noqa: BLE001
            import os

            source = os.environ.get("HERMES_SESSION_SOURCE", "")
        return isinstance(source, str) and source.strip().lower() in AUTOMATION_SOURCES

    @staticmethod
    def _scheduled(platform: Any) -> bool:
        """A scheduled job's own turn: nobody watches it work, so it gets no "at work" line (its reply still goes,
        unless the job says [SILENT])."""
        if isinstance(platform, str) and platform.strip().lower() == "cron":
            return True
        try:
            from agent.session_source import session_source_for

            source = session_source_for(platform if isinstance(platform, str) and platform else None)
        except Exception:  # noqa: BLE001
            import os

            source = os.environ.get("HERMES_SESSION_SOURCE", "")
        return isinstance(source, str) and source.strip().lower() == "cron"

    @staticmethod
    def _ambient_platform() -> str:
        """The platform of the session running now, read the way Hermes' own human-input hook reads it."""
        try:
            import os

            from gateway.session_context import get_session_env

            return _text(os.getenv("HERMES_PLATFORM") or get_session_env("HERMES_SESSION_PLATFORM")
                         or get_session_env("HERMES_SESSION_SOURCE") or "")
        except Exception:  # noqa: BLE001
            return ""

    @staticmethod
    def _place() -> tuple[str, str]:
        """The chat and the topic of the session running now, as Hermes itself knows them ("" when it has none)."""
        try:
            from gateway.session_context import get_session_env

            def one(name: str) -> str:
                value = get_session_env(name)
                return str(value).strip() if isinstance(value, (str, int)) and not isinstance(value, bool) else ""

            return one("HERMES_SESSION_CHAT_ID"), one("HERMES_SESSION_THREAD_ID")
        except Exception:  # noqa: BLE001
            return "", ""

    # ------------------------------------------------------------ approvals and questions

    def pre_tool_call(self, **kwargs: Any) -> None:
        """Tells that the agent is at work (now and then, never a stream), and reads a question's choices: Hermes'
        own "waiting on a human" hook carries the words alone."""
        session_id = _text(kwargs.get("session_id"))
        tool = _text(kwargs.get("tool_name"))
        self.progress_only.tool_started(session_id, tool)
        if tool != "clarify":
            # Pulse's own turn looks things up out of sight: no "at work" on the phone
            if not self._pulse_turn(session_id, kwargs.get("turn_id")) and not missions.is_check(session_id, kwargs.get("turn_id")):
                self._at_work(session_id, tool)
            return None
        questions = events.normalize_questions(kwargs.get("args"))
        if session_id and questions:
            with self._lock:
                self._clarify_args[session_id] = (self._clock(), questions)
                while len(self._clarify_args) > 200:
                    del self._clarify_args[next(iter(self._clarify_args))]
        return None

    def post_tool_call(self, **kwargs: Any) -> None:
        tool = _text(kwargs.get("tool_name"))
        self.progress_only.tool_done(_text(kwargs.get("session_id")), _text(kwargs.get("turn_id")), tool, kwargs.get("result"))
        if tool == handoffs.TOOL:
            handoffs.keep()
        if tool in events.TODO_TOOLS:
            self._note_plan(_text(kwargs.get("session_id")), kwargs.get("result"))

    def _note_plan(self, session_id: str, result: Any) -> None:
        """The agent's to-do list after its todo_list call (the whole list each time): how far it is, for "3 of 6"."""
        plan = events.plan_progress(result)
        if not session_id or plan is None:
            return
        with self._lock:
            self._plans.pop(session_id, None)
            self._plans[session_id] = plan
            while len(self._plans) > 200:
                del self._plans[next(iter(self._plans))]

    # ------------------------------------------------------------ a model call that failed, and nothing after

    def api_request_error(self, **kwargs: Any) -> None:
        """A model call failed. If nothing else happens in its session for a while (no retry that works, no end of
        turn), the turn is told as failed, with the provider's words. Any sign of life cancels it (alive)."""
        session_id = _text(kwargs.get("session_id"))
        platform = _text(kwargs.get("platform"))
        turn_id = _text(kwargs.get("turn_id"))
        if (not session_id or self._is_child(session_id) or platform in LOCAL_PLATFORMS or self._automation(platform)
                or self._pulse_turn(session_id, turn_id) or missions.is_check(session_id, turn_id)):
            return
        delay = failed_delay(kwargs)
        reason = failure_words(kwargs)
        profile = self._profile()
        timer = self._later(delay, lambda: self._failed_quietly(session_id, turn_id, platform, profile, reason))
        with self._lock:
            earlier = self._failing.pop(session_id, None)
            self._failing[session_id] = timer
            while len(self._failing) > 200:
                _cancel(self._failing.pop(next(iter(self._failing))))
        if earlier is not None:
            _cancel(earlier)

    def alive(self, session_id: Any) -> None:
        """Any hook of a session after a failed model call: the turn goes on, or ends and says so itself."""
        sid = _text(session_id)
        if not sid:
            return
        with self._lock:
            self._heard.pop(sid, None)
            self._heard[sid] = self._clock()
            while len(self._heard) > 500:
                del self._heard[next(iter(self._heard))]
            timer = self._failing.pop(sid, None)
        if timer is not None:
            _cancel(timer)

    def _failed_quietly(self, session_id: str, turn_id: str, platform: str, profile: str, reason: str) -> None:
        with self._lock:
            self._failing.pop(session_id, None)
            self._progress.pop(session_id, None)
            self._since.pop(session_id, None)
        self._forget_call(session_id)
        if turn_id:
            self._settle((session_id, turn_id), send=False)
        self._work_over(session_id, told_otherwise=True)
        # the same id as on_session_end's failure: if Hermes says it too, the phone hears it once
        self._enqueue(events.build(
            events.FAILED, identifier=events.event_id("failure", turn_id or uuid.uuid4().hex, session_id), profile=profile,
            session_id=session_id, platform=platform, title=self._title(session_id), body=reason,
            place=self._where(session_id), root=self._root(session_id),
        ))

    # ------------------------------------------------------------ Hermes rings the user

    def ask_call(self, session_id: Any, reason: Any, at: Any = None, in_minutes: Any = None) -> dict[str, Any]:
        """What the pluk_call_user tool does: it notes the call, which rings when this turn ends, so it opens on the
        finished result (Conduit's rule). Refused when the user did not turn calls on, for a sub-agent, and when
        the last call is too recent."""
        session = _text(session_id)
        why = events.shown_clean(reason, 200)
        store = self._store()
        settings = store.settings()
        if not settings["calls"]:
            return {"ok": False, "error": "calls_off", "note": "The user has not allowed calls. Say what you have to say in your reply instead; "
                                                               "they can allow calls in PLUK Island, Settings > Notifications."}
        if not session or not why:
            return {"ok": False, "error": "bad_request", "note": "Give one short sentence in `reason`: why you call, and the news."}
        if self._is_child(session):
            return {"ok": False, "error": "not_here", "note": "Only the main conversation can ring the user."}
        if self._profile() in settings.get("calls_off", []):
            return {"ok": False, "error": "calls_off", "note": "The user has not allowed this agent to call. Say it in your reply instead."}
        if store.calls_today(self._clock()) >= CALLS_PER_DAY:
            return {"ok": False, "error": "too_many", "note": f"You rang the user {CALLS_PER_DAY} times today already. Put the news in your reply."}
        from . import timed_calls

        if at is not None or in_minutes is not None:
            # a call for later (timed_calls.py): the server rings at that moment, long after this turn
            due = timed_calls.due_at(at, in_minutes, self._clock(), settings.get("zone") or "")
            if due is None:
                return {"ok": False, "error": "bad_time", "note": "Give `at` as the user's clock shows it (\"16:54\") or `in_minutes` (1 to 1440)."}
            try:
                timed_calls.keep(store.folder, session, self._profile(), why, self._title(session), due, self._clock())
            except timed_calls.TimedError as error:
                return {"ok": False, "error": error.code, "note": error.note}
            from . import unasked

            hour = unasked._local(due, settings.get("zone") or "").strftime("%H:%M")
            logger.info("pluk_notify: a call was set for later (session %s)", _short(session))
            return {"ok": True, "note": f"The user's phone will ring at {hour} (their clock). Tell them so in your reply; this turn does not ring."}
        if timed_calls.in_last_hour(store, self._clock()) >= timed_calls.CALLS_PER_HOUR:
            return {"ok": False, "error": "too_many", "note": f"You rang the user {timed_calls.CALLS_PER_HOUR} times within the hour already. Put the news in your reply."}
        last = store.last_call()
        gap = ANSWERED_CALL_GAP_S if last and last.get("answered") else CALL_GAP_S
        wait = gap - (self._clock() - settings["last_call_at"])
        if wait > 0:
            return {"ok": False, "error": "too_soon", "note": f"You rang the user moments ago. Put the news in your reply; you may call again in {int(wait) + 1} seconds."}
        store.keep_asked_call(session, self._profile(), why, self._clock())
        logger.info("pluk_notify: a call was asked (session %s); it rings when this turn ends", _short(session))
        return {"ok": True, "note": "The user's phone will ring when this turn ends. Finish the work and end with the result as your reply."}

    def _ring(self, session_id: str, platform: str) -> bool:
        """Rings for a call the turn asked for, now that it ended with an answer. True when it did."""
        store = self._store()
        try:
            asked = store.take_asked_call(session_id, self._clock())
        except Exception:  # noqa: BLE001 - a store that can't be read rings nobody, the reply still goes
            logger.warning("pluk_notify: the asked calls could not be read; the reply goes instead", exc_info=True)
            return False
        if not asked:
            return False
        why = str(asked.get("reason") or "")
        # the agent that asked, even when another profile's copy of the plugin heard the turn's end
        profile = str(asked.get("profile") or "") or self._profile()
        identifier = events.event_id("call", session_id, int(self._clock()))
        title = self._title(session_id)
        # kept for the PC too: the Island rings with its call screen (GET /calls)
        store.count_call(self._clock())
        store.note_call(self._clock(), {"id": identifier, "profile": profile, "session_id": session_id, "title": title,
                                        "reason": why})
        logger.info("pluk_notify: the call rings now (event %s, session %s)", identifier[:16], _short(session_id))
        self._enqueue(events.build(
            events.CALL, identifier=identifier, profile=profile,
            session_id=session_id, platform=platform, title=title, body=why,
        ))
        return True

    def _forget_call(self, session_id: str) -> None:
        """A turn that failed or was stopped rings nobody: its asked call goes, in every copy."""
        try:
            self._store().take_asked_call(session_id, self._clock())
        except Exception:  # noqa: BLE001
            pass

    def _at_work(self, session_id: str, tool: str) -> None:
        if not session_id or not tool or self._is_child(session_id):
            return
        now = self._clock()
        with self._lock:
            last = self._progress.get(session_id)
            if last is not None and now - last < PROGRESS_EVERY_S:
                return
            self._progress.pop(session_id, None)
            self._progress[session_id] = now
            self._since.setdefault(session_id, now)
            while len(self._progress) > 500:
                del self._progress[next(iter(self._progress))]
            while len(self._since) > 500:
                del self._since[next(iter(self._since))]
        platform = self._ambient_platform()
        if platform in LOCAL_PLATFORMS or self._automation(platform) or self._scheduled(platform):
            return
        whose = (self._profile(), self._title(session_id))
        with self._lock:
            self._whose.pop(session_id, None)
            self._whose[session_id] = whose
            while len(self._whose) > 500:
                del self._whose[next(iter(self._whose))]
        self._tell_at_work(session_id, tool, platform, now)
        self._beat(session_id, tool, platform)

    def _tell_at_work(self, session_id: str, tool: str, platform: str, now: float) -> None:
        with self._lock:
            plan = self._plans.get(session_id)
            since = self._since.get(session_id, now)
            asking = self._asking.get(session_id)
            whose = self._whose.get(session_id)
        # Always the turn's own agent, whichever thread tells it (the heartbeat, a wait that ends): the phone files the
        # line under its agent, and one filed under another agent is never taken off (the user's phone, 2027-01-01)
        profile, title = whose or (self._profile(), self._title(session_id))
        self._enqueue(events.build(
            # a wait that begins or ends in the same second as the last news is news of its own
            events.PROGRESS, identifier=events.event_id("progress", session_id, int(now), asking[2] if asking else ""),
            profile=profile, session_id=session_id, platform=platform, title=title, tool=tool,
            step=plan, since=int(since), asks=asking[0] if asking else "", body=asking[1] if asking else "",
        ))

    def _beat(self, session_id: str, tool: str, platform: str) -> None:
        """Keeps "at work" alive on the phone while the turn goes on (HEARTBEAT_S); the latest tool is the one told."""
        with self._lock:
            held = self._beats.get(session_id)
            if held is not None:
                self._beats[session_id] = (held[0], tool, platform)
                return
            self._heard.setdefault(session_id, self._clock())
        timer = self._later(HEARTBEAT_S, lambda: self._heartbeat(session_id))
        with self._lock:
            self._beats[session_id] = (timer, tool, platform)

    def _heartbeat(self, session_id: str) -> None:
        now = self._clock()
        with self._lock:
            held = self._beats.pop(session_id, None)
            last = self._progress.get(session_id)
            heard = self._heard.get(session_id, now)
        if held is None or last is None or now - heard > HEARTBEAT_SILENCE_S:
            return  # the turn is over, or Hermes went silent: the phone's line runs out by itself
        _, tool, platform = held
        if now - last >= HEARTBEAT_S - 1:
            with self._lock:
                if session_id not in self._progress:
                    return
                self._progress[session_id] = now
            self._tell_at_work(session_id, tool, platform, now)
        self._beat(session_id, tool, platform)

    def _stop_beat(self, session_id: str) -> None:
        with self._lock:
            held = self._beats.pop(session_id, None)
        if held is not None:
            _cancel(held[0])

    def _work_over(self, session_id: str, told_otherwise: bool) -> None:
        """The turn ended. A reply or a failure that goes out says so by itself; a turn that ends without one (stopped,
        or with nothing to say) gets its own short word, so the phone's "at work" notification never outlives it."""
        self._stop_beat(session_id)
        with self._lock:
            was_told = self._progress.pop(session_id, None) is not None
            self._since.pop(session_id, None)
            self._asking.pop(session_id, None)
            self._plans.pop(session_id, None)
            whose = self._whose.pop(session_id, None)
        if was_told and not told_otherwise:
            self._enqueue(events.build(
                events.ENDED, identifier=events.event_id("ended", session_id, int(self._clock())),
                profile=whose[0] if whose else self._profile(),
                session_id=session_id,
            ))

    def on_human_input_request(self, **kwargs: Any) -> None:
        kind = kwargs.get("kind")
        human_id = _text(kwargs.get("request_id"))
        session_id = _text(kwargs.get("session_id"))
        session_key = _text(kwargs.get("session_key"))
        platform = _text(kwargs.get("platform"))
        if not human_id:
            return
        if kind == "approval":
            # The approval hook describes it (its reason, its command) and fires just before or just after this one.
            store = self._store()
            entry = store.find_waiting(session_key=session_key, kind="approval", unlinked=True, within=PAIRING_WINDOW_S) if session_key else None
            if entry and store.link_waiting(entry, human_id):
                return
            with self._lock:
                self._human[session_key] = (self._clock(), human_id, session_id, platform)
                while len(self._human) > 200:
                    del self._human[next(iter(self._human))]
            return
        if kind in ("sudo", "secret"):
            if platform not in SECRET_LOCAL_PLATFORMS:
                self._secret_needed(SECRET_KINDS[kind], human_id, session_id, session_key, platform, kwargs.get("prompt"))
            return
        if kind != "clarify" or platform in LOCAL_PLATFORMS:
            return
        with self._lock:
            stashed = self._clarify_args.pop(session_id, None)
        questions = stashed[1] if stashed and self._clock() - stashed[0] <= CLARIFY_ARGS_S else []
        if not questions:
            prompt = events.shown_clean(kwargs.get("prompt"), 300)
            questions = [{"qid": "q0", "question": prompt}] if prompt else []
        profile = self._profile()
        # A workstream's question is named by its ref (W3), and its Bot Chat's answer to the wait needs no push
        wait = self._work.wait_title(session_id or session_key) if self._work is not None else ""
        title = wait or self._title(session_id or session_key)
        body = questions[0]["question"] if questions else ""
        self._store().note_waiting({
            "id": human_id, "human_id": human_id, "kind": "question", "profile": profile, "session_id": session_id,
            "session_key": session_key, "platform": platform, "title": title, "description": body, "questions": questions,
        })
        self._enqueue(events.build(
            events.QUESTION, identifier=events.event_id("input", human_id), profile=profile, session_id=session_id,
            session_key=session_key, platform=platform, title=title, body=body, request_id=human_id, questions=questions,
            expires=self._expires(events.QUESTION),
        ))
        self._live_asks(session_id, "question", body, human_id)
        if wait:
            self._work.wait_pushed(session_id or session_key)

    def on_session_prompt(self, **kwargs: Any) -> None:
        """The gateway opened a prompt the user answers (a newer Hermes): only the secrets other hooks do not tell,
        a password manager's unlock, a one-time code, a login to save, and a secret. Approvals, questions and sudo
        come through on_human_input_request."""
        kind = _text(kwargs.get("kind"))
        prompt_id = _text(kwargs.get("prompt_id"))
        if kind not in SECRET_KINDS or kind == "sudo" or not prompt_id:
            return
        params = kwargs.get("params") if isinstance(kwargs.get("params"), dict) else {}
        session_id = _text(kwargs.get("session_id"))
        platform = _text(kwargs.get("platform"))
        if platform in SECRET_LOCAL_PLATFORMS:
            return
        what = ""
        if kind == "secret":
            what = _text(params.get("prompt")) or _text(params.get("env_var"))
        elif kind == "vault.unlock_prompt":
            what = _text(params.get("display_name")) or _text(params.get("backend"))
        else:
            what = _text(params.get("site")) or _text(params.get("origin"))
        self._secret_needed(SECRET_KINDS[kind], prompt_id, session_id, _text(kwargs.get("session_key")), platform, what)

    def on_session_prompt_settled(self, **kwargs: Any) -> None:
        prompt_id = _text(kwargs.get("prompt_id"))
        if prompt_id:
            self._resolved(self._store().resolve_waiting(human_id=prompt_id))

    def _secret_needed(self, need: str, human_id: str, session_id: str, session_key: str, platform: str, what: Any) -> None:
        """Tells the phone the agent waits for something only the user may type. The notification says what (the
        command sudo is for, the secret's name, the site) and opens the chat, where the app asks for it masked."""
        twin = (session_id or session_key, need)
        now = self._clock()
        with self._lock:
            last = self._secrets.get(twin)
            self._secrets[twin] = now
            while len(self._secrets) > 200:
                del self._secrets[next(iter(self._secrets))]
        if last is not None and now - last <= SECRET_TWIN_S:
            return
        profile = self._profile()
        title = self._title(session_id or session_key)
        body = events.shown_clean(what, 300)
        self._store().note_waiting({
            "id": human_id, "human_id": human_id, "kind": "secret", "need": need, "profile": profile,
            "session_id": session_id, "session_key": session_key, "platform": platform, "title": title, "description": body,
        })
        self._enqueue(events.build(
            events.SECRET, identifier=events.event_id("secret", human_id), profile=profile, session_id=session_id,
            session_key=session_key, platform=platform, title=title, body=body, request_id=human_id, need=need,
        ))
        self._live_asks(session_id, "secret", "", human_id)

    def pre_approval_request(self, **kwargs: Any) -> None:
        # "smart" is Hermes' own model deciding: nobody is asked. A coalesced request waits on one already shown.
        surface = _text(kwargs.get("surface"))
        if surface in ("smart", "cli") or kwargs.get("coalesced"):
            return
        session_key = _text(kwargs.get("session_key"))
        with self._lock:
            human = self._human.pop(session_key, None)
        if human and self._clock() - human[0] > PAIRING_WINDOW_S:
            human = None
        session_id = _text(kwargs.get("session_id")) or (human[2] if human else "")
        platform = (human[3] if human else "") or self._ambient_platform()
        if platform in LOCAL_PLATFORMS:
            return
        description = events.shown_clean(kwargs.get("description"), 500)
        command = kwargs.get("command") if isinstance(kwargs.get("command"), str) else ""
        entry_id = uuid.uuid4().hex
        profile = self._profile()
        wait = self._work.wait_title(session_id or session_key) if self._work is not None else ""
        title = wait or self._title(session_id or session_key)
        if self._work is not None:
            self._work.needs_you(session_id or session_key, description)
        entry = {
            "id": entry_id, "kind": "approval", "profile": profile, "session_id": session_id, "session_key": session_key,
            "platform": platform, "title": title, "description": description, "command": command[:4000], "surface": surface,
        }
        if human:
            entry["human_id"] = human[1]
        self._store().note_waiting(entry)
        self._enqueue(events.build(
            events.APPROVAL, identifier=events.event_id("approval", entry_id), profile=profile, session_id=session_id,
            session_key=session_key, platform=platform, title=title, body=description, command=command, request_id=entry_id,
            expires=self._expires(events.APPROVAL),
        ))
        self._live_asks(session_id, "approval", description or command, entry_id)
        if wait:
            self._work.wait_pushed(session_id or session_key)

    def on_human_input_resolved(self, **kwargs: Any) -> None:
        human_id = _text(kwargs.get("request_id"))
        if not human_id:
            return
        with self._lock:
            for key in [k for k, v in self._human.items() if v[1] == human_id]:
                del self._human[key]
        entry = self._store().resolve_waiting(human_id=human_id)
        if self._work is not None and entry:
            self._work.answered(_text(entry.get("session_id")) or _text(entry.get("session_key")))
        self._resolved(entry)

    def post_approval_response(self, **kwargs: Any) -> None:
        """For an approval Hermes' "waiting on a human" hook did not name (a file-write guard, an older Hermes).
        One that hook named is ended by it, so two approvals of one session are never mixed up."""
        session_key = _text(kwargs.get("session_key"))
        if self._work is not None:
            self._work.answered(_text(kwargs.get("session_id")) or session_key)
        if session_key:
            self._resolved(self._store().resolve_waiting(session_key=session_key, kind="approval", unlinked=True))

    def _expires(self, kind: str) -> int | None:
        """When Hermes stops waiting for a request of [kind] asked now (unix seconds); None when it waits without end."""
        try:
            wait = self._waits().get(kind)
        except Exception:  # noqa: BLE001 - cannot tell: the phone keeps it until "it is settled"
            return None
        return int(self._clock()) + wait if isinstance(wait, int) and wait > 0 else None

    def _live_asks(self, session_id: str, asks: str, words: str, request_id: str) -> None:
        """The agent of a turn told "at work" now waits on the user: its live line says so at once, with what it asks
        (after Nous' Hermes Mobile), until the wait ends. A secret is named by its kind only."""
        if not session_id:
            return
        with self._lock:
            if session_id not in self._progress:
                return
            self._asking[session_id] = (asks, words, request_id)
            while len(self._asking) > 200:
                del self._asking[next(iter(self._asking))]
            held = self._beats.get(session_id)
        tool, platform = (held[1], held[2]) if held is not None else ("", self._ambient_platform())
        self._tell_at_work(session_id, tool, platform, self._clock())

    def _answered(self, entry: dict[str, Any]) -> None:
        """A wait ended: the live line of its turn goes back to what the agent does."""
        session_id = _text(entry.get("session_id"))
        with self._lock:
            asking = self._asking.get(session_id)
            if asking is None or asking[2] != _text(entry.get("id")):
                return
            del self._asking[session_id]
            told = session_id in self._progress
            held = self._beats.get(session_id)
        if told:
            tool, platform = (held[1], held[2]) if held is not None else ("", self._ambient_platform())
            self._tell_at_work(session_id, tool, platform, self._clock())

    def _resolved(self, entry: dict[str, Any] | None) -> None:
        if not entry:
            return
        # Takes the notification off the phone when the answer came from elsewhere (Telegram, the Cockpit) or the wait ended.
        self._enqueue(events.build(
            events.RESOLVED, identifier=events.event_id("resolved", entry.get("id")), profile=_text(entry.get("profile")),
            session_id=_text(entry.get("session_id")), request_id=_text(entry.get("id")),
        ))
        self._answered(entry)

    # ------------------------------------------------------------ a turn's reply, or its failure

    def _pulse_turn(self, session_id: str, turn_id: Any) -> bool:
        return self._gate is not None and bool(session_id) and self._gate.is_pulse_turn(session_id, turn_id)

    def post_llm_call(self, **kwargs: Any) -> None:
        session_id = _text(kwargs.get("session_id"))
        platform = _text(kwargs.get("platform"))
        response = kwargs.get("assistant_response")
        if self._is_child(session_id) or platform in LOCAL_PLATFORMS:
            return
        turn_id = _text(kwargs.get("turn_id"))
        if self._scheduled(platform):
            self._after_scheduled(session_id, response)
            self._file_received(session_id, response)
        if self._work is not None and self._work.turn_ended(session_id, response):
            return  # a workstream's turn tells its Bot Chat, whose answer is the one push
        title = ""
        pulse = self._pulse_turn(session_id, turn_id)
        if not pulse and not self._scheduled(platform) and self._at_computer():
            return  # the Island or the Cockpit shows this reply; Pulse's and a scheduled job's still go to the phone
        if not pulse and self.progress_only.quiet(session_id, turn_id):
            return  # the agent said this turn is only a progress update while the work goes on
        if pulse:
            # Pulse's own turn: its reply is pushed only when it is news (a follow-up, a report worth a push), titled
            # by what it is, with its words kept home when they are private (Pulse decides: pulse.pushes, push_copy).
            if not self._gate.pushes(session_id, turn_id, response):
                return
            copy = self._gate.push_copy(session_id, turn_id, response)
            title = _text(copy.get("title")) or "Pulse"
            response = copy.get("body") if isinstance(copy.get("body"), str) else response
        body = events.plain_text(response)
        if not body or events.is_silent_response(response) or self._automation(platform):
            return
        scheduled = self._scheduled(platform)
        # a scheduled watch that found nothing says so, and nobody is told (unasked.py, after Redde)
        if scheduled and unasked.is_nothing_new(body):
            return
        # a job whose result is filed in the Inbox: the user chooses whether it also tells the phone (on by default,
        # as before; URGENT always goes)
        if scheduled and not unasked.is_urgent(body) and self._filed_in_inbox(session_id) and not self._inbox_pushes():
            return
        chat, thread = self._place() if platform == "telegram" else ("", "")
        ready = events.build(
            events.REPLY, identifier=events.event_id("response", turn_id or uuid.uuid4().hex, session_id), profile=self._profile(),
            session_id=session_id, platform=platform, title=title or self._title(session_id), body=body, chat=chat, thread=thread,
            place="" if pulse else self._where(session_id), root=self._root(session_id),
            unasked=pulse or scheduled or self._check_at_night(session_id, turn_id), urgent=scheduled and unasked.is_urgent(body),
        )
        if not turn_id:
            self._enqueue(ready)
            return
        # Hermes also runs this hook for a turn that failed with text: on_session_end, right after, says which it was.
        key = (session_id, turn_id)
        timer = self._later(READY_GRACE_S, lambda: self._settle(key, send=True))
        with self._lock:
            earlier = self._ready.pop(key, None)
            self._ready[key] = (ready, timer)
            overflow = []
            while len(self._ready) > 200:
                overflow.append(self._ready.pop(next(iter(self._ready))))
        for _, old_timer in ([earlier] if earlier else []):
            _cancel(old_timer)
        for old_ready, old_timer in overflow:
            _cancel(old_timer)
            self._enqueue(old_ready)

    def _check_at_night(self, session_id: str, turn_id: Any) -> bool:
        """A mission's own check that ends in the user's quiet hours comes hushed; the user did not just ask for it."""
        if not missions.is_check(session_id, turn_id):
            return False
        try:
            settings = self._store().settings()
            return unasked.in_quiet(settings["quiet"], self._clock(), settings["zone"])
        except Exception:  # noqa: BLE001 - it rings as any reply
            return False

    def _inbox_pushes(self) -> bool:
        try:
            return self._store().settings()["inbox_push"] is not False
        except Exception:  # noqa: BLE001 - when it cannot be read, the push goes out as before
            return True

    def _file_received(self, session_id: str, response: Any) -> None:
        """A scheduled run whose job delivers to the Inbox is kept in the plugin's own list (received.py), whatever the
        profile and whoever is at the computer: Hermes' Inbox answers for one profile only, and not on every host. A
        run with nothing to say is not kept. Never stops the push."""
        try:
            text = response if isinstance(response, str) else ""
            body = events.plain_text(text)
            job_id = watches.job_of(session_id)
            if not job_id:
                return
            from cron import jobs

            job = jobs.get_job(job_id) or {}
            deliver = job.get("deliver")
            if not (isinstance(deliver, str) and any(part.strip().lower() == "inbox" for part in deliver.split(","))):
                # a task that sends elsewhere (the Brief, Telegram, nowhere): its result has its own place, and its
                # run is named so the apps leave it out of Sessions as well (the user's word, 29/12)
                received.add_quiet(session_id, folder=self._store().folder)
                return
            if not body or events.is_silent_response(text) or unasked.is_nothing_new(body):
                # nothing to read: not in « Reçus », but named, so the apps leave its session out of Sessions too
                received.add_quiet(session_id, folder=self._store().folder)
                return
            received.add(self._profile(), session_id, job_id, job.get("name"), body, folder=self._store().folder)
        except Exception:  # noqa: BLE001 - the reply goes out whatever this does
            logger.debug("pluk_notify: a scheduled run could not be filed", exc_info=True)

    @staticmethod
    def _filed_in_inbox(session_id: str) -> bool:
        """Whether this scheduled run's job delivers to Hermes' Inbox (``deliver`` names ``inbox``, alone or in a list).
        False whenever it cannot be told: the push goes out as before."""
        try:
            job_id = watches.job_of(session_id)
            if not job_id:
                return False
            from cron import jobs

            deliver = (jobs.get_job(job_id) or {}).get("deliver")
            return isinstance(deliver, str) and any(part.strip().lower() == "inbox" for part in deliver.split(","))
        except Exception:  # noqa: BLE001 - a push never fails on this
            return False

    def _after_scheduled(self, session_id: str, response: Any) -> None:
        """A scheduled run ended: a watch counts it (slows or pauses when it keeps finding nothing), and a goal's
        checkpoint keeps its PROGRESS line (pauses after two weeks without a step done). Never stops the push."""
        try:
            text = response if isinstance(response, str) else ""
            found = bool(text.strip()) and not events.is_silent_response(text) and not unasked.is_nothing_new(events.plain_text(text))
            store = self._store()
            watches.after_run(session_id, found, self._profile(), set(store.settings()["watches"]), store.folder)
            job_id = watches.job_of(session_id)
            if job_id:
                from cron import jobs

                job = jobs.get_job(job_id) or {}
                goal_id = goals.goal_of_prompt(job.get("prompt"))
                if goal_id and goals.checkpoint(goal_id, job_id, text):
                    jobs.pause_job(job_id, goals.PAUSE_REASON)
        except Exception:  # noqa: BLE001 - the reply goes out whatever this does
            logger.debug("pluk_notify: a scheduled run's bookkeeping failed", exc_info=True)

    def _where(self, session_id: str) -> str:
        try:
            return self._place_of(session_id)
        except Exception:  # noqa: BLE001 - a push never fails on its place
            return ""

    def _root(self, session_id: str) -> str:
        try:
            return self._root_of(session_id)
        except Exception:  # noqa: BLE001
            return ""

    def _at_computer(self) -> bool:
        try:
            return bool(self._in_use())
        except Exception:  # noqa: BLE001 - cannot tell, so the push goes out
            return False

    def _settle(self, key: tuple[str, str], *, send: bool) -> bool:
        with self._lock:
            held = self._ready.pop(key, None)
        if held is None:
            return False
        _cancel(held[1])
        if send:
            self._enqueue(held[0])
        return True

    def on_session_end(self, **kwargs: Any) -> None:
        session_id = _text(kwargs.get("session_id"))
        turn_id = _text(kwargs.get("turn_id"))
        platform = _text(kwargs.get("platform"))
        if self._is_child(session_id):
            return
        self.progress_only.ended(session_id)
        if self._pulse_turn(session_id, turn_id):
            # Pulse's own turn: a reply it pushes goes as any other; a failure is Pulse's to record, not the phone's
            answered = not kwargs.get("interrupted") and kwargs.get("failed") is not True
            self._settle((session_id, turn_id), send=answered)
            with self._lock:
                self._progress.pop(session_id, None)
                self._since.pop(session_id, None)
            self._gate.turn_ended(session_id, turn_id)
            return
        if self._work is not None and self._work.turn_finished(session_id, kwargs):
            # a workstream's turn, settled and told to its Bot Chat: no push and no failure notice of its own
            self._settle((session_id, turn_id), send=False)
            with self._lock:
                self._progress.pop(session_id, None)
                self._since.pop(session_id, None)
            return
        # A turn that hit its step limit still answered: its reply goes out, not a failure (Conduit's rule).
        answered = (not kwargs.get("interrupted") and kwargs.get("failed") is not True
                    and (bool(kwargs.get("completed")) or kwargs.get("failed") is False))
        if answered:
            # A call the turn asked for rings in place of the reply's notification: the reply is in the chat it opens.
            if self._ring(session_id, platform):
                self._settle((session_id, turn_id), send=False)
                self._work_over(session_id, told_otherwise=True)
                return
            self._work_over(session_id, told_otherwise=self._settle((session_id, turn_id), send=True))
            return
        self._forget_call(session_id)  # a turn that failed or was stopped rings nobody
        self._settle((session_id, turn_id), send=False)
        if kwargs.get("interrupted") or not turn_id or platform in LOCAL_PLATFORMS or self._automation(platform) or missions.is_check(session_id, turn_id):
            # (a failed check of a mission is made again by itself)
            self._work_over(session_id, told_otherwise=False)
            return  # stopped by the user, a chat closing, or nobody to tell
        self._work_over(session_id, told_otherwise=True)
        self._enqueue(events.build(
            events.FAILED, identifier=events.event_id("failure", turn_id, session_id), profile=self._profile(),
            session_id=session_id, platform=platform, title=self._title(session_id),
            place=self._where(session_id), root=self._root(session_id),
        ))


def failed_delay(call: dict[str, Any]) -> float:
    """How long a failed model call waits for a sign of life: longer when Hermes retries it, longest on a rate limit."""
    reason = _text(call.get("reason")).lower()
    error = call.get("error") if isinstance(call.get("error"), dict) else {}
    kind = _text(error.get("type")).lower()
    if call.get("status_code") == 429 or "rate" in reason or "rate" in kind:
        return FAILED_RATE_LIMITED_AFTER_S
    retries, most = call.get("retry_count"), call.get("max_retries")
    retried = call.get("retryable") is True and not (isinstance(retries, int) and isinstance(most, int) and retries >= most)
    return FAILED_RETRIED_AFTER_S if retried else FAILED_AFTER_S


def failure_words(call: dict[str, Any]) -> str:
    """"HTTP 429: <the provider's message>", at most 300 characters, or the message alone."""
    error = call.get("error") if isinstance(call.get("error"), dict) else {}
    message = events.shown_clean(error.get("message"), 300)
    code = call.get("status_code")
    words = f"HTTP {code}: {message}" if isinstance(code, int) and message else f"HTTP {code}" if isinstance(code, int) else message
    return words[:300]


def _cancel(timer: Any) -> None:
    try:
        timer.cancel()
    except Exception:  # noqa: BLE001
        pass
