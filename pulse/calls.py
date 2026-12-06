# After Hermes Conduit's notifier plugin (hermes-conduit-notifier v0.238.1, calls.py).
# MIT License, Copyright (c) 2026 Hermes Conduit contributors: see LICENSE-CONDUIT in this folder.
# Changed for PLUK Island: a PLUK stand-in, with only what the bots' work reads of Conduit's calls (PLUK's calls are the app's own).
"""Conduit's calls hear a workstream's answer said aloud; PLUK's calls go through the app, so nothing here."""
from typing import Any


def answer_in_writing(home: Any, session_id: Any, answer: Any, asked_before: Any = None) -> bool:
    """Whether a call took the answer to a workstream's question: never here."""
    return False
