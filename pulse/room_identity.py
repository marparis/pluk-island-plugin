# Taken from Hermes Conduit's notifier plugin (hermes-conduit-notifier v0.238.1, room_identity.py).
# MIT License, Copyright (c) 2026 Hermes Conduit contributors: see LICENSE-CONDUIT in this folder.
# Changed for PLUK Island: a PLUK stand-in, with only root_home, which pulse_asks reads; PLUK has no group rooms.
"""PLUK stand-in for Hermes Conduit's room_identity: the root Hermes home of a profile."""

from __future__ import annotations

from pathlib import Path
from typing import Any


def root_home(home: Any = None) -> Path:
    """The root Hermes home of ``home`` (this process's when None), where
    the installation's identity lives: Hermes' own answer where it has one
    (9e01b44 and later), else the home with ``profiles/<name>`` taken off."""
    import hermes_constants

    if home is None:
        home = hermes_constants.get_hermes_home()
    home = Path(home)
    root_of = getattr(hermes_constants, "get_default_hermes_root", None)
    if callable(root_of):
        try:
            return Path(root_of(home=home))
        except Exception:  # noqa: BLE001 - a Hermes that answers oddly gets the plain rule
            pass
    if home.parent.name == "profiles":
        return home.parent.parent
    return home
