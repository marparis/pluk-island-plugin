"""Missions an agent follows by itself: it comes back, checks, and carries on until the work is done.

The user gives a mission in plain words and never has to ask "is it finished?". On for every agent, off per agent in
the apps, in its work settings (Store settings ``follow_off``, work_api.py). Two ways in:

- **The agent says it** (``pluk_mission``): what must be true at the end, and when to look again.
- **The plugin sees it**, whatever the agent remembered: a turn that ends with something still running (a background
  command, a message to another agent, a Kanban card), an unfinished to-do list, a promise ("je te tiens au courant",
  "dans 30 minutes"), or a failure after it started working, opens a mission on the user's own words.

At its moment the server starts a hidden turn in the same chat (pulse/pulse_host.py), so the agent has all its context.
It looks at the real state, does what is left, then says so: done (with what it checked), later (when to look again), or
blocked (what it needs from the user; the mission then waits for them and costs nothing). A check with nothing to tell
answers [SILENT]: no push. The user hears of the end, or of a block.

Limits, so a mission never runs forever: MAX_CHECKS checks and MAX_AGE_S per mission (the last check reports where it
stands), MAX_OPEN missions per agent, DAY_CHECKS checks per agent and day. Never from a locked phone's call, an
incognito chat, a scheduled job, a helper, a workstream (it has its own coordinator) or Pulse. Approvals are asked as in
any turn. One thread looks at one small file; no model is called unless a check is due.
"""

from __future__ import annotations

import json
import logging
import re
import secrets
import threading
import time
from collections import OrderedDict
from pathlib import Path
from typing import Any, Callable, Optional

logger = logging.getLogger("hermes.plugins.pluk_notify")

FILE = "missions.json"
TOOL = "pluk_mission"
MARK = "[PLUK mission {id}]"
_MARK = re.compile(r"^\s*\[PLUK mission ([0-9a-f]{12})\]")
_ID = re.compile(r"^[0-9a-f]{12}$")

WATCH_S = 20
MAX_OPEN = 10            # per agent
MAX_CHECKS = 30          # per mission
MAX_AGE_S = 7 * 86400
DAY_CHECKS = 80          # per agent and day
MAX_MINUTES = 24 * 60
FIRST_MAX = 10           # the first look, whatever the agent asked (the user never has to name a moment); then its own pace
LEASE_S = 45 * 60        # a check whose turn never ended (a restart) is made again after this
BUSY_S = 120             # the chat is working: look again a little later, not counted
REFUSED_S = 60
MAX_REFUSED = 30
STOPPED_S = 30 * 60      # the user pressed Stop during a check: leave them alone for a while
PAST = 30
PACE_MIN = (5, 10, 15, 30, 30, 60)
WAIT_MIN = (10, 60, 6 * 60, 24 * 60)  # what waits for the user is looked at too: they often do it without saying so
GOAL_CHARS = 1500
LINE_CHARS = 400

# Messaging platforms: their chats belong to the messaging gateway, a hidden turn cannot be sent there.
MESSAGING = frozenset({"telegram", "discord", "whatsapp", "slack", "signal", "sms", "email", "matrix", "imessage", "mattermost",
                       "teams", "feishu", "dingtalk", "wecom", "weixin", "line", "irc", "ntfy", "homeassistant", "webhook", "api_server"})
NOT_CHATS = frozenset({"cli", "cron", "tool", "oneshot", "kanban"})

# "I'll come back to you", said in a reply. Only the agent's own promise about later, never an offer or a condition.
_PROMISE = re.compile(
    r"\bje (?:te|vous) (?:tiens|tiendrai) (?:au courant|inform)"
    r"|\bje (?:reviens|reviendrai) (?:vers (?:toi|vous)|v[ée]rifier|dans\b|(?:te|vous) |avec\b|d[èe]s\b|quand\b|une fois\b)"
    r"|\bje (?:te|vous) (?:pr[ée]viens|pr[ée]viendrai|(?:re)?dis|dirai|donnerai|[ée]cris|[ée]crirai) (?:quand|d[èe]s|une fois)"
    r"|\bje (?:v[ée]rifie|v[ée]rifierai|regarde|regarderai|relance|relancerai|surveille) (?:[^.\n?]{0,40}\b)?(?:dans \d|plus tard|quand|d[èe]s que|tout [àa] l'heure)"
    r"|\bi(?:'ll| will) (?:check back|follow up|get back to you|keep you (?:posted|updated)|let you know (?:when|once|as soon)|report back)",
    re.IGNORECASE)
_LATER = re.compile(r"\b(?:dans|in|d'ici)\s+(?:environ\s+|about\s+)?(\d{1,4}|une?|an?|one)\s*(demi[- ]heures?|minutes?|mins?\b|heures?|hours?|h\b)", re.IGNORECASE)

DESCRIPTION = (
    "Follow a mission to its end without the user having to ask about it. Whenever the user gives you work that is not "
    "fully finished and checked when your turn ends (something runs in the background, another agent must answer, a result "
    "comes later, steps are left), call this before ending the turn: action `start` with `goal`, `done_when` (what must be "
    "true, checkable) and `check_in_minutes` (when a look is worth it: 2 for a short command, 30 for a long job; the moment "
    "the user named, when they named one). PLUK wakes you in this same chat at that moment, and sooner when "
    "the commands you left running have ended. Then: look at the real state, never trust memory; do what is left; and end with "
    "`done` (with `proof`: what you checked and what it showed), `later` (`check_in_minutes`, `note`), or `blocked` "
    "(`need`: what only the user can give: an answer, a code, a choice). What you can see for yourself (a restart, a file, "
    "a page, a delivery) is `later`, even when the user is the one doing it: never wait for them to tell you. `stop` when the user drops it; `list` shows what is open here. If work you gave "
    "another agent has not moved, ask that agent again or do it yourself. Not for a repeating job (use a scheduled job), "
    "nor for work finished in this turn. Never ask the user to run /goal, /loop or a cron for this, and never ask them "
    "whether to follow up: just do it."
)
SCHEMA: dict[str, Any] = {
    "name": TOOL,
    "description": DESCRIPTION,
    "parameters": {"type": "object", "properties": {
        "action": {"type": "string", "enum": ["start", "later", "done", "blocked", "stop", "list"]},
        "id": {"type": "string", "description": "The mission's id; leave it out when only one is open in this chat."},
        "goal": {"type": "string", "description": "start: the mission, in the user's words."},
        "done_when": {"type": "string", "description": "start: what must be true for it to be finished, so it can be checked."},
        "check_in_minutes": {"type": "integer", "description": "start, later: look again in this many minutes (1 to 1440)."},
        "note": {"type": "string", "description": "start, later: where it stands, for your next look."},
        "proof": {"type": "string", "description": "done: what you checked just now and what it showed."},
        "need": {"type": "string", "description": "blocked: what you need from the user."},
    }, "required": ["action"]},
}
# Said with each message of the user. Short on purpose: it is read at every turn.
NOTE = ("(Suivi PLUK : si ce travail n'est pas fini et vérifié à la fin de ce tour, appelle pluk_mission avant de répondre ; "
        "tu seras réveillé ici pour vérifier et finir. L'utilisateur ne doit jamais avoir à demander si c'est fait.)")


def is_prompt(text: Any) -> bool:
    """Whether a turn's message is PLUK waking the agent, not the user speaking (guard.py: it allows nothing)."""
    return isinstance(text, str) and _MARK.match(text) is not None


class MissionError(Exception):
    pass


# --- the file --------------------------------------------------------------------------------------------------

def _folder(folder: Optional[Path]) -> Path:
    if folder is not None:
        return Path(folder)
    from .store import data_dir

    return data_dir()


def _read(folder: Path) -> dict[str, Any]:
    from .store import _read_json

    value = _read_json(folder / FILE)
    value = value if isinstance(value, dict) else {}

    def rows(key: str) -> list[dict[str, Any]]:
        found = value.get(key)
        return [m for m in (found if isinstance(found, list) else []) if isinstance(m, dict) and _ID.match(str(m.get("id") or ""))]

    days = value.get("days")
    return {"open": rows("open"), "past": rows("past")[-PAST:], "days": days if isinstance(days, dict) else {}}


def _change(folder: Optional[Path], change: Callable[[dict[str, Any]], Any]) -> Any:
    from .store import _exclusive, _write_json

    where = _folder(folder)
    with _exclusive(where):
        table = _read(where)
        out = change(table)
        table["past"] = table["past"][-PAST:]
        _write_json(where / FILE, table)
    return out


def _line(value: Any, maximum: int = LINE_CHARS) -> str:
    return " ".join(value.split())[:maximum] if isinstance(value, str) else ""


def _minutes(value: Any) -> Optional[int]:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        number = int(float(value))
    except (ValueError, OverflowError):
        return None
    return min(max(number, 1), MAX_MINUTES)


def pace(checks: int) -> int:
    """Minutes before the next look when nobody named a moment: often at first, then hourly."""
    return PACE_MIN[min(max(checks, 0), len(PACE_MIN) - 1)]


def _close(table: dict[str, Any], mission: dict[str, Any], state: str, words: str, now: float) -> None:
    table["open"] = [m for m in table["open"] if m["id"] != mission["id"]]
    table["past"].append({**mission, "state": state, "result": words, "ended": now})


def shown(folder: Optional[Path] = None) -> dict[str, Any]:
    """What is followed: the open missions, soonest look first, and the last ones that ended."""
    table = _read(_folder(folder))
    keys = ("id", "profile", "session_id", "goal", "done_when", "note", "due", "checks", "created", "blocked", "state", "result", "ended")

    def row(m: dict[str, Any]) -> dict[str, Any]:
        return {k: m[k] for k in keys if k in m}

    return {"open": [row(m) for m in sorted(table["open"], key=lambda m: float(m.get("due") or 9e12))],
            "past": [row(m) for m in reversed(table["past"])]}


def open_in(chat: str, profile: str, folder: Optional[Path] = None) -> list[dict[str, Any]]:
    return [m for m in _read(_folder(folder))["open"] if m.get("profile") == profile and chat and m.get("chat") == chat]


def start(profile: str, session_id: str, chat: str, goal: Any, done_when: Any = "", minutes: Optional[int] = None, note: Any = "",
          *, auto: bool = False, asked: str = "", folder: Optional[Path] = None, now: Optional[float] = None) -> dict[str, Any]:
    stamp = time.time() if now is None else now
    words = goal.strip()[:GOAL_CHARS] if isinstance(goal, str) else ""
    if not words:
        raise MissionError("a mission needs its goal")
    mission = {"id": secrets.token_hex(6), "profile": profile, "session_id": session_id, "chat": chat, "goal": words, "asked": asked.strip()[:GOAL_CHARS],
               "done_when": _line(done_when), "note": _line(note), "due": stamp + 60 * (minutes or pace(0)), "checks": 0,
               "created": stamp, "auto": auto, "unsaid": 0, "refused": 0}

    def change(table: dict[str, Any]) -> dict[str, Any]:
        if auto:
            # the plugin's own guess never doubles what this chat already follows
            for m in table["open"]:
                if m.get("profile") == profile and m.get("chat") == chat:
                    return m
        if sum(1 for m in table["open"] if m.get("profile") == profile) >= MAX_OPEN:
            raise MissionError(f"{MAX_OPEN} missions are already open for this agent; finish or stop one first")
        table["open"].append(mission)
        return mission

    return _change(folder, change)


def settle(ident: Any, action: str, *, minutes: Optional[int] = None, words: str = "", session_id: str = "",
           profile: Optional[str] = None, folder: Optional[Path] = None, now: Optional[float] = None) -> dict[str, Any]:
    """later, done, blocked or stop, for one open mission."""
    stamp = time.time() if now is None else now

    def change(table: dict[str, Any]) -> dict[str, Any]:
        for m in table["open"]:
            if m["id"] != ident or (profile is not None and m.get("profile") != profile):
                continue
            if session_id:
                m["session_id"] = session_id
            if action in ("done", "stop", "gave_up"):
                _close(table, m, action, words, stamp)
            elif action == "blocked":
                waited = int(m.get("waited") or 0)
                m.update(blocked=words or m.get("blocked") or "", waited=waited + 1, due=stamp + 60 * WAIT_MIN[min(waited, len(WAIT_MIN) - 1)])
            else:
                m.pop("blocked", None)
                m.pop("waited", None)
                m.update(due=stamp + 60 * (minutes or pace(int(m.get("checks") or 0))), **({"note": words} if words else {}))
            return m
        raise MissionError("no such open mission")

    return _change(folder, change)


# --- the checks ------------------------------------------------------------------------------------------------

def prompt(m: dict[str, Any], last: bool) -> str:
    lines = [MARK.format(id=m["id"]) + " C'est PLUK qui te réveille, pas l'utilisateur : c'est l'heure de vérifier une mission.",
             "Message de l'utilisateur : " + str(m.get("asked") or m.get("goal") or "")]
    if m.get("asked") and m["asked"] != m.get("goal"):
        lines.append("La mission, telle que tu l'as notée : " + str(m.get("goal") or ""))
    if m.get("done_when"):
        lines.append("Finie quand : " + str(m["done_when"]))
    if m.get("note"):
        lines.append("Où tu en étais : " + str(m["note"]))
    if m.get("blocked"):
        lines.append("Tu attendais de l'utilisateur : " + str(m["blocked"]) + ". Il l'a peut-être fait sans te le dire : regarde "
                     "toi-même. Si c'est fait, continue et finis. Sinon, garde la mission en blocked et réponds exactement "
                     "[SILENT] : ne le lui redemande pas.")
    lines.append(
        "1) Regarde l'état réel maintenant (processus, fichiers, réponse de l'autre agent, résultat), pas ta mémoire. "
        "2) S'il reste quelque chose que tu peux faire dans le cadre de cette mission, fais-le ; si un autre agent n'a pas "
        "répondu, relance-le ou fais-le toi-même. Rien au-delà de ce que l'utilisateur a demandé. "
        f"3) Termine par {TOOL} (id {m['id']}) : done avec la preuve de ce que tu as vérifié, later avec le moment du prochain "
        "passage, ou blocked avec ce qu'il te faut de l'utilisateur.")
    lines.append(
        "Ta réponse : si c'est fini, dis à l'utilisateur en quelques phrases ce qui est fait et vérifié ; s'il te faut quelque "
        "chose de lui, demande-le clairement ; si ça tourne encore, ou si tu lui as déjà donné ce résultat, réponds "
        "exactement [SILENT].")
    if last:
        lines.append("C'est la dernière vérification prévue : si ce n'est pas fini, dis à l'utilisateur où ça en est, ce qui "
                     "bloque et ce que tu proposes. Ne réponds pas [SILENT].")
    return "\n".join(lines)


def is_last(m: dict[str, Any], now: float) -> bool:
    return int(m.get("checks") or 0) >= MAX_CHECKS or now - float(m.get("created") or now) >= MAX_AGE_S


def take_due(folder: Path, now: float, off: set[str], day: str, busy: Callable[[str], bool]) -> list[dict[str, Any]]:
    """The missions to look at now, each taken once (two Hermes processes check once) and leased while its turn runs."""
    if not (folder / FILE).exists():
        return []
    _wake_ended(folder, now)
    # one left waiting for the user by a version before 0.16.2 has no hour: it is looked at now
    ready = [m for m in _read(folder)["open"] if (m.get("due") or m.get("blocked")) and float(m.get("due") or 0) <= now or _expired(m, now)]
    if not ready:
        return []

    def change(table: dict[str, Any]) -> list[dict[str, Any]]:
        taken = []
        days = table["days"] if table["days"].get("day") == day else {"day": day}
        table["days"] = days
        for m in list(table["open"]):
            if _expired(m, now):
                _close(table, m, "gave_up", _line(m.get("blocked")), now)  # it waited for the user a whole week
                continue
            if not (m.get("due") or m.get("blocked")) or float(m.get("due") or 0) > now:
                continue
            profile = str(m.get("profile") or "default")
            if profile in off:
                _close(table, m, "stop", "", now)
            elif busy(str(m.get("session_id") or "")):
                m["due"] = now + BUSY_S
            elif int(days.get(profile) or 0) >= DAY_CHECKS:
                m["due"] = now + 3600
            else:
                days[profile] = int(days.get(profile) or 0) + 1
                m["checks"] = int(m.get("checks") or 0) + 1
                m["due"] = now + LEASE_S
                taken.append(dict(m))
        return taken

    return _change(folder, change)


def _ended(process: str) -> bool:
    """Whether a command an agent left running is over. One this process does not know is left to the clock."""
    try:
        from tools.process_registry import process_registry

        found = process_registry.get(process)
        return found is not None and getattr(found, "exited", False) is True
    except Exception:  # noqa: BLE001 - an older Hermes: the clock alone wakes the agent
        return False


def _wake_ended(folder: Path, now: float) -> None:
    """Something an agent left running is over: its mission is looked at now, without waiting for its hour."""
    over = {p for m in _read(folder)["open"] if m.get("due") for p in (m.get("waits") or []) if _ended(str(p))}
    if not over:
        return

    def change(table: dict[str, Any]) -> None:
        for m in table["open"]:
            waits = m.get("waits") or []
            if m.get("due") and over.intersection(waits):
                m["waits"] = [p for p in waits if p not in over]
                m["due"] = min(float(m["due"]), now)

    _change(folder, change)


def _keep_waits(turn: dict[str, Any]) -> None:
    """The commands still running at the end of a turn, kept with what this chat follows."""
    left = sorted(name[len("process:"):] for name in turn["running"] if name.startswith("process:") and name != "process:")
    if not left or not open_in(turn["chat"], turn["profile"]):
        return

    def change(table: dict[str, Any]) -> None:
        for m in table["open"]:
            if m.get("profile") == turn["profile"] and m.get("chat") == turn["chat"] and not m.get("blocked"):
                m["waits"] = sorted({*(m.get("waits") or []), *left})[-20:]

    _change(None, change)


def _expired(m: dict[str, Any], now: float) -> bool:
    return bool(m.get("blocked")) and now - float(m.get("created") or now) >= MAX_AGE_S


def refused(folder: Path, ident: str, now: float) -> bool:
    """The chat would not take the turn: tried again soon, not counted. True once it gave up."""
    def change(table: dict[str, Any]) -> bool:
        for m in table["open"]:
            if m["id"] == ident:
                m["refused"] = int(m.get("refused") or 0) + 1
                m["checks"] = max(0, int(m.get("checks") or 0) - 1)
                m["due"] = now + REFUSED_S * min(m["refused"], 10)
                if m["refused"] >= MAX_REFUSED:
                    _close(table, m, "gave_up", "the chat could not be reopened", now)
                    return True
                return False
        return False

    return _change(folder, change)


def tick(folder: Path, store: Any, send: Callable[..., Any], now: float) -> int:
    """Wakes the agents whose mission is due; how many."""
    from . import unasked

    settings = store.settings()
    day = unasked._local(now, settings.get("zone") or "").strftime("%Y-%m-%d")
    woken = 0
    for m in take_due(folder, now, set(settings["follow_off"]), day, is_busy):
        try:
            sent = send(m["session_id"], prompt(m, is_last(m, now)), profile=str(m.get("profile") or ""), taking_over=lambda ids: "busy")
            ok, why = bool(sent.ok), str(sent.detail)
        except Exception as error:  # noqa: BLE001 - tried again soon
            ok, why = False, type(error).__name__
        if ok:
            woken += 1
            logger.info("pluk_notify: mission %s: check %s started", m["id"], m["checks"])
        else:
            gave_up = refused(folder, m["id"], now)
            logger.info("pluk_notify: mission %s: the chat did not take the check%s (%s)", m["id"], ", given up" if gave_up else "", why[:120])
    return woken


# --- the turns -------------------------------------------------------------------------------------------------

_lock = threading.Lock()
_turns: "OrderedDict[str, dict[str, Any]]" = OrderedDict()   # session id -> the turn it runs now
_wakes: "OrderedDict[str, None]" = OrderedDict()             # "session/turn" of the checks, for hooks.py
_skip: Callable[[str, Any], bool] = lambda session_id, turn_id: False


def is_busy(session_id: str) -> bool:
    with _lock:
        turn = _turns.get(session_id)
        return turn is not None and time.time() - turn["at"] < LEASE_S


def is_check(session_id: Any, turn_id: Any) -> bool:
    """Whether this turn is one of ours (hooks.py: no "at work" line on the phone, no failure notice of its own)."""
    with _lock:
        return f"{session_id}/{turn_id}" in _wakes


def _bot() -> str:
    from .turn_notes import _bot as bot

    return bot()


def _chat(session_id: str) -> str:
    from . import push_place

    return push_place.chat_root(session_id) or session_id


def _on(profile: str) -> bool:
    from .store import Store

    return profile not in Store().settings()["follow_off"]


def _followable(session_id: Any, platform: Any, turn_id: Any) -> bool:
    if not isinstance(session_id, str) or not session_id:
        return False
    from . import cron_runs, turn_notes
    from .hooks import Hooks

    name = platform.strip().lower() if isinstance(platform, str) else ""
    if name in MESSAGING or name in NOT_CHATS or Hooks._automation(platform) or Hooks._scheduled(platform) or cron_runs.is_run(session_id):
        return False
    return not _skip(session_id, turn_id) and not turn_notes.session_has(session_id, "incognito")


def pre_llm_call(**kwargs: Any) -> Optional[dict[str, str]]:
    try:
        return _turn_starts(kwargs)
    except Exception:  # noqa: BLE001 - a turn never breaks on its follow-up
        logger.debug("pluk_notify: a mission's turn could not be noted", exc_info=True)
        return None


def _turn_starts(kwargs: dict[str, Any]) -> Optional[dict[str, str]]:
    session_id, turn_id = kwargs.get("session_id"), kwargs.get("turn_id")
    if not _followable(session_id, kwargs.get("platform"), turn_id):
        return None
    words = kwargs.get("user_message") if isinstance(kwargs.get("user_message"), str) else ""
    from . import pc_work

    if pc_work.is_prompt(words):
        words = ""  # a PC's result: its words are not the user's, they open no mission
    found = _MARK.match(words)
    profile = _bot()
    if not found and not _on(profile):
        return None
    chat = _chat(session_id)
    turn = {"at": time.time(), "turn_id": turn_id, "profile": profile, "chat": chat, "check": found.group(1) if found else "",
            "words": words, "tools": 0, "running": set(), "plan": None, "touched": False, "reply": ""}
    with _lock:
        _turns[session_id] = turn
        _turns.move_to_end(session_id)
        while len(_turns) > 200:
            _turns.popitem(last=False)
        if found:
            _wakes[f"{session_id}/{turn_id}"] = None
            while len(_wakes) > 200:
                _wakes.popitem(last=False)
    if found:
        return None  # the check's own text says it all
    followed = open_in(chat, profile)
    if not followed:
        return {"context": NOTE}
    lines = "\n".join(f"- {m['id']} : {_line(m['goal'], 160)}" + (f" (attend l'utilisateur : {m['blocked']})" if m.get("blocked") else "")
                      for m in followed[:5])
    return {"context": NOTE + "\n(Missions suivies dans ce chat ; mets-les à jour avec pluk_mission si ce message les change ou les arrête :\n"
            + lines + ")"}


def _unwrapped(tool: Any, args: Any) -> tuple[str, dict[str, Any]]:
    """The tool really called: Hermes' tool_call carries another tool's name and arguments."""
    args = args if isinstance(args, dict) else {}
    if tool == "tool_call":
        inner = args.get("arguments", args.get("args"))
        if isinstance(inner, str):
            try:
                inner = json.loads(inner)
            except ValueError:
                inner = {}
        return str(args.get("name") or args.get("tool_name") or ""), inner if isinstance(inner, dict) else {}
    return str(tool or ""), args


def _data(result: Any) -> dict[str, Any]:
    if isinstance(result, str):
        try:
            result = json.loads(result)
        except ValueError:
            return {}
    return result if isinstance(result, dict) else {}


def _turn_of(kwargs: dict[str, Any]) -> Optional[dict[str, Any]]:
    """The turn a hook speaks of. A side question or a review runs under its chat's id with a turn of its own: not it."""
    asked = kwargs.get("turn_id")
    with _lock:
        turn = _turns.get(str(kwargs.get("session_id") or ""))
        if turn is not None and (not asked or turn["turn_id"] == asked):
            return turn
        # Hermes compressed the chat during the turn: it goes on under a new id
        return next((t for t in _turns.values() if asked and t["turn_id"] == asked), None)


def post_tool_call(**kwargs: Any) -> None:
    try:
        turn = _turn_of(kwargs)
        if turn is None:
            return
        from . import events

        tool, args = _unwrapped(kwargs.get("tool_name"), kwargs.get("args"))
        data = _data(kwargs.get("result"))
        turn["tools"] += 1
        turn["at"] = time.time()  # still working
        failed = bool(data.get("error")) or str(kwargs.get("status") or "") in ("error", "blocked", "cancelled")
        process = str(data.get("session_id") or args.get("session_id") or "")
        # Hermes also moves a long command to the background by itself
        if tool == "terminal" and not failed and (args.get("background") is True or data.get("status") == "yielded_to_background"):
            turn["running"].add("process:" + process)
        elif tool == "process":
            if str(data.get("status") or "").lower() in ("exited", "finished", "completed", "killed", "not_found"):
                turn["running"].discard("process:" + process)
        elif tool in ("message_agent", "kanban_create") and not failed:
            turn["running"].add(tool)
        elif tool in events.TODO_TOOLS:
            turn["plan"] = events.plan_progress(kwargs.get("result")) or turn["plan"]
    except Exception:  # noqa: BLE001
        logger.debug("pluk_notify: a tool call could not be noted for missions", exc_info=True)


def post_llm_call(**kwargs: Any) -> None:
    turn = _turn_of(kwargs)
    if turn is not None and isinstance(kwargs.get("assistant_response"), str):
        turn["reply"] = kwargs["assistant_response"]


def said_when(reply: str) -> Optional[int]:
    """The minutes a promise names ("je regarde dans 30 minutes"), if any."""
    found = _LATER.search(reply)
    if not found:
        return None
    number = int(found.group(1)) if found.group(1).isdigit() else 1
    unit = found.group(2).lower()
    if unit.startswith("demi"):
        return 30
    return _minutes(number if unit.startswith("min") else number * 60)


def unfinished(turn: dict[str, Any], failed: bool) -> Optional[tuple[int, str]]:
    """Why this turn's work is not over, and when to look (minutes); None when it looks finished."""
    reply = str(turn.get("reply") or "")
    tail = reply.strip()[-300:]
    asks = tail.rstrip(" *_`)»\"").endswith("?")
    if failed:
        return (2, "le dernier tour a échoué en plein travail") if turn["tools"] else None
    promise = _PROMISE.search(reply)
    when = said_when(reply) if promise else None
    if turn["running"]:
        return when or 5, "quelque chose tournait encore à la fin du tour"
    if asks:
        return None  # it waits for the user's answer
    if promise:
        return when or 10, "tu as dit que tu reviendrais dessus"
    plan = turn.get("plan")
    if plan and plan[0] < plan[1]:
        return 2, f"ta liste en était à {plan[0]} sur {plan[1]}"
    return None


def on_session_end(**kwargs: Any) -> None:
    try:
        _turn_ends(kwargs)
    except MissionError as error:
        logger.info("pluk_notify: a mission was not opened: %s", error)
    except Exception:  # noqa: BLE001
        logger.debug("pluk_notify: a mission's turn could not be settled", exc_info=True)


def _turn_ends(kwargs: dict[str, Any]) -> None:
    turn = _turn_of(kwargs)
    if turn is None:
        return
    try:
        _settle_turn(turn, kwargs)
    finally:
        _keep_waits(turn)


def _settle_turn(turn: dict[str, Any], kwargs: dict[str, Any]) -> None:
    from . import events, guard

    session_id = str(kwargs.get("session_id") or "")
    with _lock:
        for key in [k for k, t in _turns.items() if t is turn]:
            del _turns[key]
    stopped, failed = bool(kwargs.get("interrupted")), kwargs.get("failed") is True
    left = unfinished(turn, failed)
    if turn["check"]:
        _check_ended(turn, session_id, stopped, failed, left, events.is_silent_response(turn["reply"]))
        return
    if stopped:
        return
    followed = open_in(turn["chat"], turn["profile"])
    if any(m.get("session_id") != session_id for m in followed):  # the chat moved on to a new session (compression)
        _change(None, lambda table: [m.update(session_id=session_id) for m in table["open"]
                                     if m.get("profile") == turn["profile"] and m.get("chat") == turn["chat"]])
    for m in followed:  # what waited for the user got their answer: look at it soon
        if m.get("blocked") and not turn["touched"]:
            settle(m["id"], "later", minutes=10, session_id=session_id)
    if turn["touched"] or followed or left is None or guard.asked_locked(session_id):
        return
    minutes, why = left
    m = start(turn["profile"], session_id, turn["chat"], turn["words"], minutes=minutes, note=why, auto=True)
    logger.info("pluk_notify: mission %s opened by itself, first look in %s min", m["id"], minutes)


def _check_ended(turn: dict[str, Any], session_id: str, stopped: bool, failed: bool, left: Optional[tuple[int, str]],
                 silent: bool) -> None:
    ident, folder, now = turn["check"], _folder(None), time.time()
    m = next((m for m in _read(folder)["open"] if m["id"] == ident), None)
    if m is None:
        return  # done or stopped in that turn
    if is_last(m, now) and not stopped and not failed:
        settle(ident, "gave_up", session_id=session_id)
    elif turn["touched"]:
        return
    elif stopped:
        settle(ident, "later", minutes=STOPPED_S // 60, session_id=session_id)
    elif m.get("blocked") and (failed or silent):  # still waiting for the user
        settle(ident, "blocked", session_id=session_id)
    elif failed or silent or left is not None:
        settle(ident, "later", minutes=None if failed or left is None else left[0] if left[0] > 5 else None, session_id=session_id)
    else:
        # It told the user something and forgot the tool: one more look, then taken as finished.
        def change(table: dict[str, Any]) -> None:
            for row in table["open"]:
                if row["id"] == ident:
                    row["unsaid"] = int(row.get("unsaid") or 0) + 1
                    row["session_id"] = session_id
                    row["due"] = now + 60 * pace(int(row.get("checks") or 0))
                    if row["unsaid"] >= 2:
                        _close(table, row, "done", "", now)

        _change(folder, change)


# --- the tool --------------------------------------------------------------------------------------------------

def handle(args: Any, session_id: Any, turn_id: Any = None) -> dict[str, Any]:
    args = args if isinstance(args, dict) else {}
    action = args.get("action")
    session = str(session_id or "")
    turn = _turn_of({"session_id": session, "turn_id": turn_id})
    if turn is None:
        raise MissionError("this chat is not one PLUK can follow; say in your reply what is left")
    chat, profile = turn["chat"], turn["profile"]
    followed = open_in(chat, profile)
    if action == "list":
        return {"ok": True, "missions": [{k: m.get(k) for k in ("id", "goal", "done_when", "note", "blocked", "checks")} for m in followed]}
    if action == "start":
        # The user never has to name a moment: an agent that asks for a far one (30 minutes for a 15 minute wait, on
        # 2027-01-01) is still woken soon, and then says when to look again. A moment they did name is the latest.
        named = None if turn["check"] else said_when(turn["words"])
        minutes = min(_minutes(args.get("check_in_minutes")) or named or pace(0), named or FIRST_MAX)
        m = start(profile, session, chat, args.get("goal"), args.get("done_when"), minutes, args.get("note"),
                  asked="" if turn["check"] else turn["words"])
        turn["touched"] = True
        return {"ok": True, "id": m["id"], "next": f"You will be woken in this chat in {minutes} min."}
    if action not in ("later", "done", "blocked", "stop"):
        raise MissionError("action is start, later, done, blocked, stop or list")
    ident = str(args.get("id") or turn["check"] or (followed[0]["id"] if len(followed) == 1 else ""))
    if ident not in {m["id"] for m in followed} and ident != turn["check"]:
        raise MissionError("name the mission by its id: " + (", ".join(m["id"] for m in followed) or "none is open in this chat"))
    words = _line(args.get({"done": "proof", "blocked": "need"}.get(action, "note")))
    if action == "done" and len(words) < 10:
        raise MissionError("check the real result first, then give `proof`: what you looked at and what it showed")
    if action == "blocked" and not words:
        raise MissionError("say in `need` what you need from the user, and ask them in your reply")
    minutes = _minutes(args.get("check_in_minutes"))
    if action == "later" and not turn["check"]:
        # still the user's own turn: no look was made yet, so a far moment waits for the first one, as in `start`
        named = said_when(turn["words"])
        minutes = min(minutes or named or pace(0), named or FIRST_MAX)
    settle(ident, action, minutes=minutes, words=words, session_id=session, profile=profile)
    turn["touched"] = True
    return {"ok": True, "id": ident}


def handler(args: Any = None, session_id: Any = None, turn_id: Any = None, **_: Any) -> str:
    try:
        answer = handle(args, session_id, turn_id)
    except MissionError as error:
        answer = {"ok": False, "error": str(error)}
    except Exception:  # noqa: BLE001 - a tool must never raise
        logger.warning("pluk_notify: the mission tool failed", exc_info=True)
        answer = {"ok": False, "error": "unavailable; say in your reply what is left"}
    return json.dumps(answer, ensure_ascii=False)


def _offered() -> bool:
    try:
        return _on(_bot())
    except Exception:  # noqa: BLE001
        return False


_watch: Optional[threading.Thread] = None
_stop = threading.Event()  # the running thread's own: a new thread gets a new one


def start_watch() -> None:
    """Looks at one small file every WATCH_S, and only in the process that runs the chats."""
    global _watch, _stop
    if _watch is not None and _watch.is_alive():
        return
    stop = _stop = threading.Event()

    def run() -> None:
        from . import pc_work
        from .pulse import pulse_host
        from .store import Store

        while not stop.wait(WATCH_S):
            try:
                store = Store()
                if (store.folder / FILE).exists() and pulse_host.available():
                    tick(store.folder, store, pulse_host.send, time.time())
                if (store.folder / pc_work.FILE).exists() and pulse_host.available():
                    pc_work.deliver(store.folder, pulse_host.send, time.time())  # what an agent on the user's PC gave back
            except Exception:  # noqa: BLE001 - the next look tries again
                logger.debug("pluk_notify: the missions' look failed once", exc_info=True)

    _watch = threading.Thread(target=run, name="pluk-notify-missions", daemon=True)
    _watch.start()


def stop_watch() -> None:
    global _watch
    _stop.set()
    _watch = None  # a start that follows at once starts a new one, even while this one ends


def register(ctx: Any, skip: Callable[[str, Any], bool]) -> None:
    """[skip]: whether a turn is a helper's, a workstream's or Pulse's (they are followed elsewhere)."""
    global _skip
    if not hasattr(ctx, "register_tool"):
        return
    _skip = skip
    for name, function in (("pre_llm_call", pre_llm_call), ("post_tool_call", post_tool_call), ("post_llm_call", post_llm_call),
                           ("on_session_end", on_session_end)):
        ctx.register_hook(name, function)
    tool = {"name": TOOL, "toolset": "pluk", "schema": SCHEMA, "handler": handler, "check_fn": _offered}
    try:
        ctx.register_tool(**tool, description=DESCRIPTION, emoji="\u23f1")
    except TypeError:  # a Hermes without the display fields
        ctx.register_tool(**tool)
    start_watch()
