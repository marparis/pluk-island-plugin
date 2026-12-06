# After Hermes Conduit's notifier plugin (hermes-conduit-notifier v0.238.1, room_work_news.py).
# MIT License, Copyright (c) 2026 Hermes Conduit contributors: see LICENSE-CONDUIT in this folder.
# Changed for PLUK Island: a PLUK stand-in, with only what the bots' work reads of Conduit's room news (PLUK has no rooms).
"""Run work's news in Conduit's Linked Rooms. PLUK has no rooms."""
from typing import Any

NO_ROOMS = "There are no rooms on this Hermes."


def ask_home(home: Any, room_id: Any, profile: Any) -> str:
    return NO_ROOMS
