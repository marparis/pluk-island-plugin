"""An agent's answer keeps going when the app leaves the screen.

The apps keep their live link with Hermes (/api/ws) only while they are on screen. When the link closes, Hermes parks
the conversation and, after ``dashboard.ws_orphan_reap_grace_s`` (20 seconds by default), interrupts a turn it does not
see working: on a phone, an answer stopped as soon as the user switched to another app, and no notification came
(user's report, 2026-12-14). Hermes' own setting is the cure: with 30 minutes, the turn finishes, its end is stored and
the "answer ready" notification goes out as usual.

So the plugin sets it once, by itself, in the main Hermes home (the Dashboard's): no command for the user to type.
Only Hermes' default is changed: a value somebody chose (another number, 0 for "never", or the environment variable)
is left as it is. The value is set with Hermes' own command (``hermes config set``), which keeps the file's other
settings. Hermes reads it when its service starts, so the service restarts by itself once no turn runs (updater.py),
as it does after an update of the plugin.
"""

from __future__ import annotations

import contextlib
import logging
import os
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any, Callable

logger = logging.getLogger(__name__)

KEY = "dashboard.ws_orphan_reap_grace_s"
ENV = "HERMES_TUI_WS_ORPHAN_REAP_GRACE_S"
# Hermes' default: what the plugin replaces. Anything else was chosen by somebody.
HERMES_DEFAULT = 20.0
# Thirty minutes: a long answer, its tools and its approvals fit in it.
WANTED = 1800.0
SET_TIMEOUT_S = 60.0


def launch_home() -> Path:
    """The main Hermes home, whose config the Dashboard reads (a profile's own home is under its ``profiles``)."""
    home = Path(os.environ.get("HERMES_HOME") or (Path.home() / ".hermes"))
    if home.parent.name == "profiles":
        home = home.parent.parent
    return home


def configured(home: Path) -> Any:
    """The value written in ``home``'s config.yaml, or None when it says nothing (Hermes' default then)."""
    try:
        import yaml  # Hermes depends on it

        with open(home / "config.yaml", encoding="utf-8") as f:
            data = yaml.safe_load(f)
    except Exception:  # noqa: BLE001 - no config yet: Hermes' defaults
        return None
    section = data.get("dashboard") if isinstance(data, dict) else None
    return section.get("ws_orphan_reap_grace_s") if isinstance(section, dict) else None


def _number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def needs_raise(value: Any) -> bool:
    """True when the value is Hermes' default (unset, or 20): the one the plugin may change."""
    if value is None:
        return True
    number = _number(value)
    return number is not None and number == HERMES_DEFAULT


def running_grace() -> float | None:
    """The grace this process runs with, when it serves the apps' live link; None when it does not."""
    module = sys.modules.get("tui_gateway.server")
    return _number(getattr(module, "_WS_ORPHAN_REAP_GRACE_S", None)) if module is not None else None


def _own_config_value() -> Any:
    """The value in the config this process reads itself (Hermes' own loader, as the live link does at start)."""
    from hermes_cli.config import load_config

    section = load_config().get("dashboard")
    return section.get("ws_orphan_reap_grace_s") if isinstance(section, dict) else None


def stale(read: Callable[[], Any] | None = None) -> bool:
    """True when this process still runs a shorter grace than its own config now says: it must restart to use it.
    Never true twice in a row: after the restart the process reads the new value."""
    try:
        if os.environ.get(ENV, "").strip():
            return False
        running = running_grace()
        if running is None or running == 0:
            return False
        wanted = _number((read or _own_config_value)())
        return wanted is not None and (wanted == 0 or wanted > running)
    except Exception:  # noqa: BLE001 - no Hermes loader here: nothing to restart for
        return False


def _set(home: Path, run: Callable[..., Any]) -> bool:
    env = {**os.environ, "HERMES_HOME": str(home)}
    try:
        done = run([sys.executable, "-m", "hermes_cli.main", "config", "set", KEY, str(int(WANTED))], env=env,
                   stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace",
                   timeout=SET_TIMEOUT_S, start_new_session=True)
    except (OSError, subprocess.SubprocessError):
        return False
    return getattr(done, "returncode", 1) == 0


def ensure(home: Path | None = None, run: Callable[..., Any] = subprocess.run) -> bool:
    """Sets the grace when Hermes' default is still in place. True when it was written now. Never raises."""
    try:
        if os.environ.get(ENV, "").strip():
            return False
        home = home or launch_home()
        if not (home / "config.yaml").is_file() or not needs_raise(configured(home)):
            return False
        from . import store

        folder = store.data_dir()
        with store._exclusive(folder):  # noqa: SLF001 - one process at a time, the others then see it written
            if not needs_raise(configured(home)):
                return False
            written = _set(home, run)
        if written:
            logger.info("pluk_notify: answers now keep going for %d minutes after the app leaves (%s)", WANTED // 60, KEY)
        else:
            logger.info("pluk_notify: could not set %s; answers may stop when the app leaves", KEY)
        return written
    except Exception:  # noqa: BLE001 - the notifications never depend on this
        logger.debug("pluk_notify: setting %s failed", KEY, exc_info=True)
        return False


def start() -> None:
    """Runs [ensure] once, beside the process's start-up (Hermes' command takes a moment)."""
    threading.Thread(target=ensure, name="pluk-notify-reply-grace", daemon=True).start()


def state(home: Path | None = None) -> dict[str, Any]:
    """For `status`: the grace written in the config, and whether a service still has to restart to use it."""
    with contextlib.suppress(Exception):
        home = home or launch_home()
        value = _number(configured(home))
        return {"reply_grace_s": HERMES_DEFAULT if value is None else value, "reply_grace_env": bool(os.environ.get(ENV, "").strip())}
    return {"reply_grace_s": None, "reply_grace_env": False}
