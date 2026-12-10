"""A fixed signing key for the Dashboard's password sign-in, so the apps stay signed in when Hermes restarts.

With the password sign-in (the "basic" provider), Hermes signs every session with a key. When none is set
(``dashboard.basic_auth.secret`` in config.yaml, or ``HERMES_DASHBOARD_BASIC_AUTH_SECRET``), it draws a new one each
time the Dashboard starts, and every restart ends every session: the phone, the watch, the Island and the Cockpit all
have to sign in again (plugins/dashboard_auth/basic, ``_resolve_secret``). Hermes' own advice is to set one.

So that nobody has to type a command on the server, the plugin does it once: when the password sign-in is in use and
no usable key is set, it writes a random one to Hermes' ``.env`` (read at every start, hermes_cli/env_loader.py), the
file kept private (0600). It never replaces a key that is set, never logs or returns the key, and touches nothing when
another sign-in is used. The key takes effect at the Dashboard's next start; from then on, restarts keep the sessions.
"""
from __future__ import annotations

import base64
import logging
import os
import re
import secrets
import tempfile
import json
import time
from pathlib import Path
from typing import Any, Mapping, Optional

logger = logging.getLogger(__name__)

ENV_NAME = "HERMES_DASHBOARD_BASIC_AUTH_SECRET"
_SHELL_TEXT = ("$(", "`", "${")
_LINE = re.compile(r"^\s*(?:export\s+)?" + ENV_NAME + r"\s*=(.*)$")


def _usable(value: Any) -> bool:
    text = str(value or "").strip().strip("'\"")
    return bool(text) and not any(mark in text for mark in _SHELL_TEXT)


def _basic_section(config: Mapping[str, Any]) -> Optional[Mapping[str, Any]]:
    dashboard = config.get("dashboard") if isinstance(config, Mapping) else None
    section = dashboard.get("basic_auth") if isinstance(dashboard, Mapping) else None
    return section if isinstance(section, Mapping) else None


def _read_config(home: Path) -> Mapping[str, Any]:
    try:
        import yaml

        data = yaml.safe_load((home / "config.yaml").read_text(encoding="utf-8"))
        return data if isinstance(data, Mapping) else {}
    except Exception:  # noqa: BLE001 - no config, or one we cannot read: treated as empty
        return {}


def needed(home: Path, environ: Mapping[str, str], config: Optional[Mapping[str, Any]] = None) -> bool:
    """Whether the password sign-in is in use and has no usable key, in the environment, the .env or config.yaml."""
    config = _read_config(home) if config is None else config
    section = _basic_section(config)
    uses_basic = section is not None or any(k.startswith("HERMES_DASHBOARD_BASIC_AUTH_") and k != ENV_NAME and v for k, v in environ.items())
    if not uses_basic:
        return False
    if _usable(environ.get(ENV_NAME)) or (section is not None and _usable(section.get("secret"))):
        return False
    try:
        for line in (home / ".env").read_text(encoding="utf-8").splitlines():
            m = _LINE.match(line)
            if m and _usable(m.group(1)):
                return False
    except OSError:
        pass
    return True


def write_key(home: Path) -> bool:
    """Writes a random key to ``home/.env``, replacing only an unusable line of ours (shell text, empty). True if written."""
    env = home / ".env"
    try:
        old = env.read_text(encoding="utf-8").splitlines() if env.exists() else []
    except OSError:
        return False
    key = base64.b64encode(secrets.token_bytes(32)).decode("ascii")
    kept = [line for line in old if not _LINE.match(line)]
    lines = kept + ["# Set by the PLUK plugin: keeps the apps signed in when Hermes restarts (password sign-in).",
                    f"{ENV_NAME}={key}"]
    fd, tmp = tempfile.mkstemp(prefix=".env.", dir=str(home))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
        os.chmod(tmp, 0o600)
        os.replace(tmp, env)
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        return False
    return True


def ensure(home: Path, environ: Optional[Mapping[str, str]] = None) -> str:
    """'written', 'present' (nothing to do) or 'failed'. One process at a time (a lock file beside .env)."""
    environ = os.environ if environ is None else environ
    if not needed(home, environ):
        return "present"
    lock = home / ".pluk-signin-key.lock"
    try:
        fd = os.open(str(lock), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except OSError:
        return "present"  # another process is writing it
    try:
        os.close(fd)
        if not needed(home, environ):
            return "present"
        ok = write_key(home)
        logger.info("pluk_notify: %s", "the Dashboard's sign-in now has a fixed signing key (next start)" if ok else "could not set the Dashboard's signing key")
        return "written" if ok else "failed"
    finally:
        try:
            os.unlink(lock)
        except OSError:
            pass


# ---- what the apps are told about it (GET /signin-health) ----------------------------------------------------------

#: When this process started: a refusal soon after it, with no fixed key, is a restart that signed the apps out.
STARTED_AT = time.time()
#: The refusals the Dashboard's audit log (logs/dashboard-auth.log, one JSON object a line) notes when an app's session is
#: turned down. Only their time, kind and Hermes' short reason travel: never an address, a path or a token.
_REFUSALS = {"refresh_failure", "session_verify_failure", "session_rejected", "token_auth_failure", "ws_ticket_rejected", "native_token_failure"}
_WORD = re.compile(r"^[a-z0-9_.:-]{1,60}$")
_TAIL_BYTES = 256 * 1024


def key_state(home: Path, environ: Mapping[str, str], config: Optional[Mapping[str, Any]] = None) -> str:
    """'not_password' (another sign-in), 'active' (the running Dashboard uses a fixed key), 'next_start' (written, used
    from the Dashboard's next start) or 'missing'."""
    config = _read_config(home) if config is None else config
    section = _basic_section(config)
    if section is None and not any(k.startswith("HERMES_DASHBOARD_BASIC_AUTH_") and k != ENV_NAME and v for k, v in environ.items()):
        return "not_password"
    if _usable(environ.get(ENV_NAME)) or (section is not None and _usable(section.get("secret"))):
        return "active"
    return "missing" if needed(home, environ, config) else "next_start"


def _tail_lines(path: Path) -> list:
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - _TAIL_BYTES))
            data = f.read()
    except OSError:
        return []
    lines = data.decode("utf-8", "replace").splitlines()
    return lines[1:] if size > _TAIL_BYTES else lines  # the first may be cut


def refusals(home: Path, limit: int = 5) -> list:
    """The newest refusals, newest first: {"at", "event", "reason"}."""
    logs = home / "logs"
    lines = _tail_lines(logs / "dashboard-auth.log")
    if len(lines) < 50:
        lines = _tail_lines(logs / "dashboard-auth.log.1") + lines
    out = []
    for line in reversed(lines):
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if not isinstance(entry, dict) or entry.get("event") not in _REFUSALS:
            continue
        at, reason = entry.get("ts"), entry.get("reason")
        out.append({
            "at": at if isinstance(at, str) and len(at) <= 40 else "",
            "event": entry["event"],
            "reason": reason if isinstance(reason, str) and _WORD.match(reason) else "",
        })
        if len(out) >= limit:
            break
    return out


def health(home: Path, environ: Optional[Mapping[str, str]] = None) -> dict:
    environ = os.environ if environ is None else environ
    return {"key": key_state(home, environ), "started_at": STARTED_AT, "refusals": refusals(home)}
