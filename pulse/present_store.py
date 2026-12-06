# After Hermes Conduit's notifier plugin (hermes-conduit-notifier v0.238.1, present_store.py).
# MIT License, Copyright (c) 2026 Hermes Conduit contributors: see LICENSE-CONDUIT in this folder.
# Changed for PLUK Island: a PLUK stand-in, with only the room asks the bots' work reads (PLUK has no rooms, so none).
"""Conduit's cards and asks store. PLUK has no rooms: no room ask is ever kept, so none is found."""
from typing import Any, Optional

MAX_PREVIEW_CHARS = 2000


class PresentError(Exception):
    pass


def first_line(text: Any) -> str:
    return str(text or "").strip().splitlines()[0] if str(text or "").strip() else ""


class PresentStore:
    def __init__(self, home: Any) -> None:
        self.home = home

    def room_ask(self, prompt_id: Any) -> Optional[dict]:
        return None

    def ask_room_work(self, *args: Any, **kwargs: Any) -> Any:
        raise PresentError("There are no rooms on this Hermes.")
