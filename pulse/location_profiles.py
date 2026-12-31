"""PLUK stand-in for Hermes Conduit's location_profiles: no profile shares a location here (see location_store.py).

``profile_homes`` is real: the bots' workstreams list the user's other bots with it (work_tool._bots). It answered an
empty list until 0.15.12, so a bot whose workstreams are on was refused message_agent and sent to work_ask, which then
found no other bot: it could reach none of them (seen 2026-12-31)."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable


def store_for(home: Any, make: Callable[[Any], Any]) -> tuple[Any, None]:
    return make(home), None


def profile_homes(home: Path) -> list[tuple[str, Path]]:
    """The user's other profiles on this Hermes, as (name, home): the ones that have chats, never ``home`` itself."""
    from . import pulse_report

    return pulse_report.profile_homes(Path(home))
