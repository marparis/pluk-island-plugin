# After Hermes Conduit's notifier plugin (hermes-conduit-notifier v0.238.1, room_asks.py).
# MIT License, Copyright (c) 2026 Hermes Conduit contributors: see LICENSE-CONDUIT in this folder.
# Changed for PLUK Island: a PLUK stand-in, with only what the bots' work reads of Conduit's Linked Rooms asks (PLUK has no rooms).
"""Ask me first, in Conduit's Linked Rooms. PLUK has no rooms, so never available."""
from typing import Any


def available() -> bool:
    return False


def _room_name(room_id: Any) -> str:
    return "the room"


def _nudge(*args: Any, **kwargs: Any) -> None:
    return None


def frame(text: Any, *args: Any, **kwargs: Any) -> Any:
    return text
