"""A message to another bot keeps going when the chat that sent it closes.

`message_agent` hands the message to a background delivery process (Hermes'
tools/bot_mode_dm.py: `--run-delivery`, or `--wait-reply` for a relayed one),
and that process waits for the other bot's reply. Hermes kills a chat's
background processes when the chat closes (agent/client_lifecycle.py), and it
closes a Dashboard chat whose client left 20 s ago: the phone locking was
enough to cut the hand-off. Hermes keeps a process marked `persist_on_release`
(tools/process_registry.py), so each delivery process is marked once, right
after `message_agent`. The idea comes from Redde (goosehouse-llc/redde).

Nothing is changed if Hermes moved its registry: the hand-off then works as
before.
"""

from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)

TOOL = "message_agent"
RUNNER = "bot_mode_dm"
MODES = ("--run-delivery", "--wait-reply")


def is_delivery(command: Any) -> bool:
    """Whether a background process's command is one of message_agent's delivery processes."""
    text = command if isinstance(command, str) else " ".join(map(str, command)) if isinstance(command, (list, tuple)) else ""
    return RUNNER in text and any(mode in text for mode in MODES)


def keep(registry: Any = None) -> int:
    """Marks the running delivery processes to outlive their chat; returns how many were marked now."""
    if registry is None:
        try:
            from tools.process_registry import process_registry as registry
        except Exception:  # noqa: BLE001 - an older or newer Hermes: nothing to mark
            return 0
    lock = getattr(registry, "_lock", None)
    running = getattr(registry, "_running", None)
    if lock is None or not isinstance(running, dict):
        return 0
    marked = 0
    with lock:
        for process in list(running.values()):
            if not hasattr(process, "persist_on_release") or process.persist_on_release:
                continue
            if is_delivery(getattr(process, "command", "")):
                process.persist_on_release = True
                marked += 1
    if marked:
        logger.info("pluk_notify: %d message to another bot kept going past its chat", marked)
    return marked


# ------------------------------------------------------------ asking before a hand-off
# When the user turned it on (Settings › Notifications in the app), a bot asks before it hands work to another
# bot: `message_agent` goes through Hermes' own approval gate (a pre_tool_call "approve", Hermes 0.22.2+), so the
# card is Hermes' usual one, on the phone, the PC or Telegram, with "always" kept per target bot. Only in a chat
# someone follows: a scheduled job, a Kanban worker, a sub-agent or a one-shot run is never stopped by it, since
# nobody could say yes there. The idea comes from Redde (goosehouse-llc/redde).

UNATTENDED = frozenset({"cron", "kanban", "tool", "oneshot", "subagent", "child", "delegate", "pulse", "automation", "webhook"})


def _source() -> str:
    try:
        import os

        from gateway.session_context import get_session_env

        return str(get_session_env("HERMES_SESSION_SOURCE") or os.environ.get("HERMES_SESSION_SOURCE") or "").strip().lower()
    except Exception:  # noqa: BLE001
        import os

        return os.environ.get("HERMES_SESSION_SOURCE", "").strip().lower()


def _targets(args: Any) -> list[str]:
    raw = args.get("target") if isinstance(args, dict) else None
    if not isinstance(raw, str):
        return []
    return sorted({t.strip().lower()[:64] for t in raw.split(",") if t.strip()})[:8]


def ask_before(tool_name: Any, args: Any, enabled: bool, source: str | None = None) -> dict | None:
    """The directive that sends a hand-off through Hermes' approval gate, or None to let it go."""
    if not enabled or tool_name != TOOL or not isinstance(args, dict):
        return None
    if isinstance(args.get("cancel"), str) and args["cancel"].strip():
        return None  # withdrawing one's own request needs no yes
    targets = _targets(args)
    if not targets:
        return None
    if (source if source is not None else _source()) in UNATTENDED:
        return None
    message = str(args.get("message") or "").strip().replace("\n", " ")
    what = (message[:200] + "…") if len(message) > 200 else message
    who = ", ".join(targets)
    return {"action": "approve", "message": f"Hand the work to {who}" + (f": {what}" if what else ""),
            "rule_key": "pluk_handoff:" + who}


def register(ctx: Any) -> None:
    """Its own pre_tool_call, apart from the quiet hooks: the directive must reach Hermes. It never raises."""

    def pre_tool_call(**kwargs: Any) -> dict | None:
        try:
            if kwargs.get("tool_name") != TOOL:
                return None
            from .store import Store

            return ask_before(kwargs.get("tool_name"), kwargs.get("args"), Store().settings().get("ask_handoff") is True)
        except Exception:  # noqa: BLE001
            logger.warning("pluk_notify: asking before a hand-off failed", exc_info=True)
            return None

    try:
        ctx.register_hook("pre_tool_call", pre_tool_call)
    except Exception:  # noqa: BLE001
        logger.info("pluk_notify: this Hermes has no pre_tool_call hook for hand-offs")
