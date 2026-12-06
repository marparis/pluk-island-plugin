# After Hermes Conduit's notifier plugin (hermes-conduit-notifier v0.238.1, room_setup.py).
# MIT License, Copyright (c) 2026 Hermes Conduit contributors: see LICENSE-CONDUIT in this folder.
# Changed for PLUK Island: a PLUK stand-in, with only the approval mode's reading and a profile's config scope.
"""What the bots' work reads of Conduit's room setup: Hermes' approval mode as its config names it, and the
scope for reading another profile's config and secrets."""
from contextlib import nullcontext
from typing import Any


def _approval_mode(value: Any) -> str:
    # tools.approval_context._normalize_approval_mode
    if isinstance(value, bool):
        return "off" if value is False else "manual"
    if isinstance(value, str) and value.strip().lower() in ("manual", "smart", "off"):
        return value.strip().lower()
    return "manual"


def profile_scope(profile: str) -> Any:
    """Hermes' scope for reading ``profile``'s config and secrets; nothing to scope on a Hermes without profile
    hosting."""
    try:
        from hermes_cli.web_server_profiles import _config_profile_scope
    except ImportError as exc:
        if exc.name not in ("hermes_cli", "hermes_cli.web_server_profiles"):
            raise
        return nullcontext()
    return _config_profile_scope(profile)
