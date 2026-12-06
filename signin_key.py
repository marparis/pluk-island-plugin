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
