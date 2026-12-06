# After Hermes Conduit's notifier plugin (hermes-conduit-notifier v0.238.1, clarify_loop.py).
# MIT License, Copyright (c) 2026 Hermes Conduit contributors: see LICENSE-CONDUIT in this folder.
# Changed for PLUK Island: a PLUK stand-in, with only what the bots' work reads of Conduit's question loop.
"""Conduit's question loop marks agent-to-agent turns by their source; PLUK has no such turns."""
from typing import Any

A2A_SOURCE = "a2a"


def _session_source(session_id: Any) -> str:
    return ""


def forget_sources() -> None:
    return None
