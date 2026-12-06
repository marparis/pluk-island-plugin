# After Hermes Conduit's notifier plugin (hermes-conduit-notifier v0.238.1, room_chats.py).
# MIT License, Copyright (c) 2026 Hermes Conduit contributors: see LICENSE-CONDUIT in this folder.
# Changed for PLUK Island: a PLUK stand-in, with only whether a chat still exists.
"""Whether a profile still has a chat."""
import logging
from typing import Any

logger = logging.getLogger("hermes.plugins.pluk_notify")


def _chat_exists(home: Any, chat_id: str) -> bool:
    """Whether the profile at ``home`` still has the chat; True when its sessions can't be read."""
    try:
        from . import hermes_store

        db = hermes_store.open_store(home)
    except Exception:  # noqa: BLE001 - no session store here (tests, older Hermes)
        return True
    try:
        return db.get_session(chat_id) is not None
    except Exception:  # noqa: BLE001
        logger.debug("pluk_notify: couldn't look up chat %s", chat_id, exc_info=True)
        return True
    finally:
        try:
            db.close()
        except Exception:  # noqa: BLE001
            logger.debug("pluk_notify: couldn't close the session store", exc_info=True)
