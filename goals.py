"""Goals with checkpoints (the idea comes from Redde, goosehouse-llc/redde; this code is ours).

An agent proposes a plan for a goal the user gave it: steps for the user, steps for itself. Once the user agrees, its
pluk_goal tool keeps it here (goals.json, the store's lock), and it makes a checkpoint with its own cronjob tool: a
scheduled job whose prompt starts with "[goal:<id>]". The apps show each goal with its steps; the user ticks theirs,
the agent ticks its own with the tool. At each checkpoint the agent starts its reply with a "PROGRESS:" line (kept
here, shown in the apps) and may ask a question. After two weeks with no step ticked, the checkpoint pauses itself
(hooks.py calls checkpoint()), so a forgotten goal stops costing anything.

The agent's own steps also go on Hermes' Kanban board, as cards to sort (triage): never dispatched to a worker by
themselves, so they cost nothing; a step ticked done archives its card. The board stays Hermes' own (its functions,
its lock); when it cannot be reached, the goal works the same without cards.
"""

from __future__ import annotations

import json
import re
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Optional

FILE = "goals.json"
TOOL = "pluk_goal"
MAX_GOALS = 20
MAX_STEPS = 12
TITLE_CHARS = 120
STEP_CHARS = 160
STALE_S = 14 * 86400
PAUSE_REASON = "PLUK: no step done in two weeks"
_ID = re.compile(r"^[0-9a-f]{12}$")
_MARK = re.compile(r"\[goal:([0-9a-f]{12})\]")
_PROGRESS = re.compile(r"^\s*PROGRESS:\s*(.+)$", re.IGNORECASE | re.MULTILINE)
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


class GoalError(ValueError):
    pass


class HermesBoard:
    """Hermes' Kanban board, through its own functions (hermes_cli.kanban_db)."""

    def add(self, title: str, body: str, profile: str, key: str) -> str:
        from hermes_cli import kanban_db as kb
        from hermes_cli import kanban_db_connect as kbc

        with kbc.connect_closing() as conn:
            return str(kb.create_task(conn, title=title, body=body, created_by=profile, triage=True, idempotency_key=key))

    def done(self, card: str) -> None:
        from hermes_cli import kanban_db as kb
        from hermes_cli import kanban_db_connect as kbc

        with kbc.connect_closing() as conn:
            kb.archive_task(conn, card)


def _board_or(board: Any) -> Any:
    return board if board is not None else HermesBoard()


def put_on_board(goal: dict[str, Any], board: Any = None, folder: Optional[Path] = None) -> int:
    """The goal's agent steps as cards to sort; their ids kept on the steps. How many cards were made."""
    board = _board_or(board)
    cards: dict[str, str] = {}
    for step in goal.get("steps") or []:
        if step.get("who") != "agent" or step.get("card"):
            continue
        try:
            cards[step["id"]] = board.add(f"{goal['title']} : {step['text']}"[:200],
                                          f"A step of the user's goal \"{goal['title']}\" (PLUK, goal {goal['id']}).",
                                          str(goal.get("profile") or "default"), f"pluk-goal-{goal['id']}-{step['id']}")
        except Exception:  # noqa: BLE001 - no board here: the goal works without its cards
            return 0
    if not cards:
        return 0

    def change(rows: list[dict[str, Any]]) -> None:
        for g in rows:
            if g["id"] == goal["id"]:
                for step in g.get("steps") or []:
                    if step["id"] in cards:
                        step["card"] = cards[step["id"]]

    _change(folder, change)
    return len(cards)


def _archive(cards: list[str], board: Any) -> None:
    board = _board_or(board)
    for card in cards:
        try:
            board.done(card)
        except Exception:  # noqa: BLE001 - the card stays; the goal is right anyway
            pass


def _folder(folder: Optional[Path]) -> Path:
    if folder is not None:
        return Path(folder)
    from .store import data_dir

    return data_dir()


def _line(value: Any, maximum: int) -> str:
    return " ".join(_CONTROL.sub(" ", value).split())[:maximum] if isinstance(value, str) else ""


def goals(folder: Optional[Path] = None) -> list[dict[str, Any]]:
    from .store import _read_json

    value = _read_json(_folder(folder) / FILE)
    return [g for g in (value if isinstance(value, list) else []) if isinstance(g, dict) and isinstance(g.get("id"), str)][:MAX_GOALS]


def _change(folder: Optional[Path], change: Callable[[list[dict[str, Any]]], Any]) -> Any:
    from .store import _exclusive, _write_json

    where = _folder(folder)
    with _exclusive(where):
        rows = goals(where)
        out = change(rows)
        _write_json(where / FILE, rows[:MAX_GOALS])
    return out


def add(profile: str, title: Any, steps: Any, folder: Optional[Path] = None, now: Optional[float] = None) -> dict[str, Any]:
    stamp = int(time.time() if now is None else now)
    head = _line(title, TITLE_CHARS)
    if not head:
        raise GoalError("a goal needs a title")
    clean = []
    for step in steps if isinstance(steps, list) else []:
        text = _line(step.get("text") if isinstance(step, dict) else step, STEP_CHARS)
        who = step.get("who") if isinstance(step, dict) else "user"
        if text:
            clean.append({"id": uuid.uuid4().hex[:12], "text": text, "who": "agent" if who == "agent" else "user", "done": False})
    if not clean:
        raise GoalError("a goal needs at least one step")
    goal = {"id": uuid.uuid4().hex[:12], "profile": profile, "title": head, "steps": clean[:MAX_STEPS], "job": "",
            "created": stamp, "progress_at": stamp, "progress": "", "paused": False}

    def change(rows: list[dict[str, Any]]) -> dict[str, Any]:
        if len(rows) >= MAX_GOALS:
            raise GoalError(f"at most {MAX_GOALS} goals; the user can remove one in PLUK")
        rows.append(goal)
        return goal

    return _change(folder, change)


def tick(goal_id: Any, step_id: Any, done: Any, folder: Optional[Path] = None, now: Optional[float] = None,
         board: Any = None) -> dict[str, Any]:
    if not isinstance(goal_id, str) or not _ID.match(goal_id) or not isinstance(step_id, str) or not _ID.match(step_id):
        raise GoalError("a step is named by its goal's id and its own")
    if not isinstance(done, bool):
        raise GoalError("`done` is true or false")
    stamp = int(time.time() if now is None else now)

    finished: list[str] = []

    def change(rows: list[dict[str, Any]]) -> dict[str, Any]:
        for goal in rows:
            if goal["id"] == goal_id:
                for step in goal.get("steps") or []:
                    if step.get("id") == step_id:
                        if step.get("done") != done:
                            step["done"] = done
                            goal["progress_at"] = stamp
                            if done and step.get("card"):
                                finished.append(step.pop("card"))
                        return goal
        raise GoalError("no such step")

    goal = _change(folder, change)
    if finished:
        _archive(finished, board)
    return goal


def remove(goal_id: Any, folder: Optional[Path] = None, board: Any = None) -> None:
    if not isinstance(goal_id, str) or not _ID.match(goal_id):
        raise GoalError("a goal is named by its id")
    cards: list[str] = []

    def change(rows: list[dict[str, Any]]) -> None:
        for g in rows:
            if g["id"] == goal_id:
                cards.extend(s["card"] for s in g.get("steps") or [] if s.get("card") and not s.get("done"))
        rows[:] = [g for g in rows if g["id"] != goal_id]

    _change(folder, change)
    if cards:
        _archive(cards, board)


def goal_of_prompt(prompt: Any) -> str:
    match = _MARK.search(prompt if isinstance(prompt, str) else "")
    return match.group(1) if match else ""


def checkpoint(goal_id: str, job_id: str, reply: Any, folder: Optional[Path] = None, now: Optional[float] = None) -> bool:
    """A checkpoint ran: its job is linked, its PROGRESS line kept. True when the goal went two weeks without a step
    done, so its checkpoint should pause."""
    stamp = time.time() if now is None else now
    match = _PROGRESS.search(reply if isinstance(reply, str) else "")

    def change(rows: list[dict[str, Any]]) -> bool:
        for goal in rows:
            if goal["id"] == goal_id:
                goal["job"] = job_id
                if match:
                    goal["progress"] = _line(match.group(1), 200)
                stale = stamp - float(goal.get("progress_at") or stamp) > STALE_S
                if stale:
                    goal["paused"] = True
                return stale
        return False

    return _change(folder, change)


DESCRIPTION = (
    "The user's goals with their steps, shown in PLUK Island (Brief) where the user ticks their own steps. When the user "
    "gives you a goal, propose a short plan in your reply first: a few steps, each for the user or for you. Only once they "
    "agree, save it with action `add`, then make a checkpoint with your cronjob tool (once a week is a good pace) whose "
    "prompt starts with \"[goal:<id>]\" and asks you to start your reply with one line \"PROGRESS: ...\" (how far it is), "
    "then help or ask one question. Tick your own steps with `tick` when they are done. `list` shows the goals and ids."
)

SCHEMA: dict[str, Any] = {
    "name": TOOL,
    "description": DESCRIPTION,
    "parameters": {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["add", "tick", "list"]},
            "title": {"type": "string", "description": "The goal, in the user's words (add)."},
            "steps": {"type": "array", "items": {"type": "object", "properties": {
                "text": {"type": "string"}, "who": {"type": "string", "enum": ["user", "agent"]}}}, "description": "The steps (add)."},
            "goal_id": {"type": "string"}, "step_id": {"type": "string"},
            "done": {"type": "boolean", "description": "tick: done (true) or not (false)."},
        },
        "required": ["action"],
    },
}


def handler(args: Any, profile: str, folder: Optional[Path] = None, board: Any = None) -> str:
    args = args if isinstance(args, dict) else {}
    try:
        action = args.get("action")
        if action == "add":
            goal = add(profile, args.get("title"), args.get("steps"), folder)
            cards = put_on_board(goal, board, folder)
            return json.dumps({"ok": True, "goal": goal, "cards": cards,
                               "next": f"Make its checkpoint with cronjob; start its prompt with [goal:{goal['id']}]."})
        if action == "tick":
            return json.dumps({"ok": True, "goal": tick(args.get("goal_id"), args.get("step_id"), args.get("done", True), folder, board=board)})
        if action == "list":
            return json.dumps({"ok": True, "goals": goals(folder)})
        return json.dumps({"ok": False, "error": "action is add, tick or list"})
    except GoalError as error:
        return json.dumps({"ok": False, "error": str(error)})


def register(ctx: Any) -> None:
    if not hasattr(ctx, "register_tool"):
        return
    try:
        mine = str(ctx.profile_name or "default")
    except Exception:  # noqa: BLE001
        mine = "default"

    def bound(args: Any = None, **_: Any) -> str:
        return handler(args, mine)

    tool = {"name": TOOL, "toolset": "pluk", "schema": SCHEMA, "handler": bound}
    try:
        ctx.register_tool(**tool, description=DESCRIPTION, emoji="\U0001F3AF")
    except TypeError:
        ctx.register_tool(**tool)
