"""An incognito chat keeps nothing: the plugin refuses the agent's tools that would keep something.

An incognito chat (the idea comes from Redde, goosehouse-llc/redde) used to ask the agent, in a note, not to keep
anything; nothing stopped it. Now, in a session that carries the "incognito" note (turn_notes.py), the
``pre_tool_call`` hook refuses every tool that writes somewhere that lasts: Hermes' memory and user profile, skills,
scheduled jobs, the user's task list, goals and widgets, and the memory providers' own "remember" tools. The agent gets
a sentence it can repeat to the user. Reading, searching and the rest of the turn work as usual, and the app deletes the
chat in Hermes when the user leaves it.

What this does not cover: a memory provider that copies every finished turn by itself (Hermes' external memory sync)
works without a tool call, so no hook sees it.
"""

from __future__ import annotations

import functools
from typing import Any, Optional

# Tools that keep something beyond the chat, by their exact name.
KEEPING = frozenset({
    "memory", "skill_manage", "cronjob_manage",
    # PLUK's own: the user's task list, goals and home-screen widgets last
    "pluk_todo", "pluk_goal", "pluk_widget", "pluk_mission",
    # memory providers that ship with Hermes
    "brv_curate", "retaindb_remember", "retaindb_upload_file", "retaindb_ingest_file",
})
# Any other tool whose name says it stores a memory (another provider's).
_KEEPING_WORDS = ("remember", "memorize", "memorise", "add_memory", "save_memory", "store_memory", "fact_store", "conclude")

MESSAGE = ("Chat incognito : l'utilisateur a demandé que rien ne soit gardé, donc cet outil est refusé ici "
           "(mémoire, profil, compétences, tâches planifiées, liste de tâches). Réponds sans rien enregistrer ; "
           "s'il veut garder quelque chose, il le fera dans un chat normal.")
# When the chat's notes can't be read just now: the keeping tool is refused rather than let through unchecked.
UNCHECKED = ("Cet outil garde quelque chose, et le plugin n'a pas pu vérifier tout de suite si ce chat est incognito : "
             "il est refusé. Réessaie dans un moment, ou réponds sans rien enregistrer.")


def keeps(tool_name: Any) -> bool:
    name = str(tool_name or "").strip().lower()
    if not name:
        return False
    if name in KEEPING:
        return True
    return any(word in name for word in _KEEPING_WORDS)


def before(session_id: Any, tool_name: Any, *, is_incognito=None) -> Optional[dict]:
    """A block for a keeping tool in an incognito session, or None. Never raises."""
    try:
        if not keeps(tool_name) or not isinstance(session_id, str) or not session_id:
            return None
        if is_incognito is None:
            from . import turn_notes

            is_incognito = functools.partial(turn_notes.session_has, strict=True)
        return {"action": "block", "message": MESSAGE} if is_incognito(session_id, "incognito") else None
    except Exception:  # noqa: BLE001 - not checked: a keeping tool doesn't run (fails closed, as Hermes for a rule that raised)
        return {"action": "block", "message": UNCHECKED}
