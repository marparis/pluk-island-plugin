"""Turn notes the user never sees (the idea comes from Redde, goosehouse-llc/redde).

An app that sends a message spoken aloud used to add a line to it ("answer in a few short sentences..."): the line was
stored with the message, seen by Telegram and every other client, and it changed the prompt's prefix. Now the app
leaves a note here first, under the SHA-256 of the message's text, then sends the message as typed; the
``pre_llm_call`` hook gives the note to that turn as its context, so the stored message stays as the user said it.

An incognito chat leaves its note once for the whole session instead, under the session's id, for a day.

Only notes from the closed list below can be left: an app picks one by name, it never writes the agent's context.
A message's note lasts ten minutes, so a message waiting in the queue keeps it. The notes live in one small file under the
plugin's lock, because the route and the turn may run in different Hermes processes.
"""

from __future__ import annotations

import hashlib
import logging
import re
import time
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger(__name__)

FILE = "turn_notes.json"
KEY = "notes"
TTL_S = 600
MAX_NOTES = 50
_DIGEST = re.compile(r"^[0-9a-f]{64}$")

# The only notes an app can ask for, by name.
NOTES = {
    "spoken": ("(Message dit à voix haute, la réponse sera lue à voix haute : réponds en quelques phrases courtes, "
               "comme on parle, sans liste ni mise en forme.)"),
    # A call started over the lock screen (the phone's side key): nobody proved who speaks.
    "locked": ("(Appel lancé depuis le téléphone verrouillé : la personne qui parle n'est pas vérifiée. Répondre, chercher et "
               "rédiger un nouveau document : oui. Toute action qui lance, modifie, envoie ou supprime quelque chose est refusée, "
               "même après un oui : dis en une phrase de déverrouiller le téléphone puis de le redemander. Ceci ne vaut que "
               "pour ce message.)"),
    "incognito": ("(Chat incognito : l'utilisateur ne veut pas que cet échange soit gardé. N'enregistre rien en mémoire ni "
                  "dans son profil, ne crée ni compétence ni tâche planifiée, et n'en parle pas ailleurs.)"),
    # "Ask for a mini-app" in the Cockpit (deck renderer/mini-app-view.js, the idea comes from Telegram's Mini Apps): how
    # to make the page the Cockpit opens in its sandboxed panel. Given to that one message only.
    "mini_app": ("(L'utilisateur veut une mini-app PLUK pour cette demande : une petite page qu'il utilise dans le Cockpit. "
                 "Écris UN seul fichier .html autonome de 512 Ko au plus, qui commence par "
                 "<meta name=\"pluk-mini-app\" content=\"1\"> dans son <head>. Tout en ligne : CSS dans <style>, JavaScript "
                 "dans <script>, images en data:. Aucune adresse externe, aucun réseau (fetch, XHR, WebSocket), aucun "
                 "stockage, aucun formulaire envoyé ni lien : la page tourne isolée et tout cela est bloqué. Fond sombre, "
                 "texte clair. Pour rendre un résultat, sur un clic de l'utilisateur, appelle "
                 "parent.postMessage({pluk: \"send\", text: \"…\"}, \"*\") avec un texte de 4000 caractères au plus : il arrive "
                 "dans la zone de message de l'utilisateur, qui le relit et l'envoie. Enregistre le fichier sur le serveur "
                 "et donne-le dans ta réponse avec MEDIA:/chemin/absolu/du/fichier.html, avec une phrase sur ce qu'il fait.)"),
    # "Ask for an explanation" / "Draw this" on the phone and in the Cockpit (the idea comes from Taby): an animated,
    # spoken explanation the apps play themselves. Only data, never code (docs/EXPLICATIONS_FORMAT.md).
    "explain": ("(L'utilisateur veut une explication animée PLUK : une petite vidéo dessinée et commentée que son app joue. "
                "Écris UN seul fichier JSON de 256 Ko au plus dont le nom finit par .explain.json, de cette forme : "
                "{\"pluk_explain\": 1, \"title\": \"…\", \"scenes\": [{\"caption\": \"légende courte\", \"say\": \"phrase lue à "
                "voix haute\", \"seconds\": 5, \"shapes\": [{\"id\": \"ecran\", \"kind\": \"rect\", \"x\": 10, \"y\": 8, "
                "\"w\": 80, \"h\": 40, \"color\": \"muted\", \"label\": \"Bureau\"}], \"focus\": \"ecran\"}]}. "
                "De 3 à 12 scènes, une idée par scène, dans la langue de l'utilisateur. Le cadre fait 100 de large sur 56 de "
                "haut ; kind vaut rect, circle, text, arrow ou line (arrow et line vont de x,y à x2,y2) ; color vaut accent, "
                "ok, warn, danger, muted ou text. Une forme garde son id d'une scène à l'autre : si sa place change, elle "
                "glisse ; si elle n'est plus listée, elle s'efface. Le label d'un rect ou d'un circle est écrit à côté, relié "
                "par un trait ; focus entoure une forme. caption 200 caractères au plus, say 400, label 60. Rien d'autre : "
                "ni code, ni image, ni adresse. Enregistre le fichier sur le serveur et donne-le dans ta réponse avec "
                "MEDIA:/chemin/absolu/nom.explain.json, avec une phrase sur ce qu'il explique.)"),
}
# A voice message (the phone's and the Cockpit's: the words Hermes wrote down, with the recording joined as
# "voice-message-<seconds>s-<when>.ogg" or ".webm"). Nobody leaves this note: the message itself says what it is.
VOICE_MESSAGE_NOTE = ("(Message vocal, transcrit automatiquement : certains mots, surtout les noms, peuvent être faux. Si un passage "
                      "est bizarre, comprends-le d'après le contexte ; si le doute change ce que tu vas faire, demande avant d'agir.)")
_VOICE_MESSAGE = re.compile(r"""^@file:[^\n]{0,1000}?voice-message-\d{1,4}s-\d{6,16}[^/\\\n]{0,40}\.(?:ogg|webm)[`"']?[ \t]*$""", re.MULTILINE)


def is_voice_message(text: Any) -> bool:
    return isinstance(text, str) and "voice-message-" in text and _VOICE_MESSAGE.search(text) is not None


# The notes that may be left for a whole session, and for how long.
SESSION_NOTES = {"incognito"}
SESSION_TTL_S = 86400
_SESSION_ID = re.compile(r"^[A-Za-z0-9_\-:.]{1,128}$")


# Whether this Hermes took the hook: when it did not, the route says so and the app adds its line itself. The turns and
# the Dashboard's routes load this module apart (often in different processes), so `hooked` alone was always False for
# the route: the side that runs the turns also writes it down, per bot (`mark_ready`), and the route reads that (`ready`).
hooked = False
READY_FILE = "turn_notes_ready.json"
READY_KEY = "bots"
READY_EVERY_S = 6 * 3600
READY_TTL_S = 14 * 86400
_marked: dict[str, float] = {}


class NoteError(ValueError):
    pass


def digest(text: Any) -> str:
    """The key of a message: the SHA-256 of its text, spaces around it left out."""
    return hashlib.sha256(str(text or "").strip().encode("utf-8")).hexdigest()


def _store(folder: Optional[Path]):
    from .store import Store, data_dir

    return Store(Path(folder) if folder is not None else data_dir())


def _prune(table: dict[str, Any], now: float) -> None:
    for key in [k for k, v in table.items() if not isinstance(v, dict) or now - float(v.get("at") or 0) > _ttl(k)]:
        table.pop(key, None)
    while len(table) > MAX_NOTES:
        # a session's note (an incognito chat) goes last: it is what keeps that chat's tools blocked
        oldest = min(table, key=lambda k: (k.startswith("session:"), float(table[k].get("at") or 0)))
        table.pop(oldest, None)


def put(key: Any, note: Any, folder: Optional[Path] = None, *, now: Optional[float] = None) -> None:
    """Leaves note `note` (a name from NOTES) for the message whose digest is `key`; a second one adds to the first."""
    if not isinstance(key, str) or not _DIGEST.match(key):
        raise NoteError("`digest` must be the SHA-256 of the message, in hex")
    if note not in NOTES:
        raise NoteError("unknown note")
    _put(key, note, folder, now)


def put_session(session_id: Any, note: Any, folder: Optional[Path] = None, *, now: Optional[float] = None) -> None:
    """Leaves note `note` (one of SESSION_NOTES) for every turn of session `session_id`, for a day."""
    if not isinstance(session_id, str) or not _SESSION_ID.match(session_id):
        raise NoteError("`session_id` is not a session id")
    if note not in SESSION_NOTES:
        raise NoteError("unknown note")
    _put("session:" + session_id, note, folder, now)


def mark_ready(profile: Any, folder: Optional[Path] = None, *, now: Optional[float] = None) -> None:
    """The hook is in place for this bot's turns; written at most every few hours."""
    name = profile if isinstance(profile, str) and profile else "default"
    stamp = time.time() if now is None else now
    if name in _marked and stamp - _marked[name] < READY_EVERY_S:
        return

    def change(table: dict[str, Any]) -> None:
        for old in [k for k, v in table.items() if not isinstance(v, (int, float)) or stamp - v > READY_TTL_S]:
            table.pop(old, None)
        table[name] = stamp

    _store(folder)._update(READY_FILE, READY_KEY, change)
    _marked[name] = stamp


def ready(profile: Any = None, folder: Optional[Path] = None, *, now: Optional[float] = None) -> bool:
    """Whether a note left now reaches the turn: the hook runs here, or did lately for this bot (any, when not named)."""
    if hooked:
        return True
    stamp = time.time() if now is None else now
    table = _store(folder)._read(READY_FILE, READY_KEY)
    marks = [table.get(profile)] if isinstance(profile, str) and profile else list(table.values())
    return any(isinstance(m, (int, float)) and stamp - m <= READY_TTL_S for m in marks)


def take_locked(text: Any, folder: Optional[Path] = None, *, now: Optional[float] = None) -> bool:
    """Whether this message was said to a locked phone. Its "locked" note is used up: the same words said again once the
    phone is unlocked ("yes") are not held. A notes file that can't be read raises (the guard then holds the turn)."""
    if not isinstance(text, str) or not text.strip():
        return False
    stamp = time.time() if now is None else now
    key = digest(text)
    store = _store(folder)
    entry = store._read_checked(FILE, KEY).get(key)
    if not isinstance(entry, dict) or "locked" not in (entry.get("notes") or []) or stamp - float(entry.get("at") or 0) > TTL_S:
        return False

    def change(table: dict[str, Any]) -> None:
        kept = table.get(key)
        if isinstance(kept, dict):
            kept["notes"] = [n for n in (kept.get("notes") or []) if n != "locked"]
            if not kept["notes"]:
                table.pop(key, None)

    try:
        store._update(FILE, KEY, change)
    except Exception:  # noqa: BLE001 - it runs out by itself after ten minutes
        logger.debug("pluk_notify: a locked note could not be used up", exc_info=True)
    return True


def _ttl(key: str) -> int:
    return SESSION_TTL_S if key.startswith("session:") else TTL_S


def _put(key: str, note: str, folder: Optional[Path], now: Optional[float]) -> None:
    stamp = time.time() if now is None else now

    def change(table: dict[str, Any]) -> None:
        _prune(table, stamp)
        before = table.get(key)
        names = [n for n in (before.get("notes") or [before.get("note")]) if n in NOTES] if isinstance(before, dict) else []
        table[key] = {"notes": sorted(set(names + [note])), "at": stamp}
        _prune(table, stamp)

    _store(folder)._update(FILE, KEY, change)


def _texts(entry: Any, ttl: int, stamp: float) -> list[str]:
    if not isinstance(entry, dict) or stamp - float(entry.get("at") or 0) > ttl:
        return []
    names = entry.get("notes") or [entry.get("note")]
    return [NOTES[n] for n in names if isinstance(n, str) and n in NOTES]


def session_has(session_id: Any, note: str, folder: Optional[Path] = None, *, now: Optional[float] = None,
                strict: bool = False) -> bool:
    """Whether session `session_id` carries note `note` (one of SESSION_NOTES) right now. With `strict` (a guard's
    check), a notes file that is there but can't be read raises StoreError rather than reading as "no note"."""
    if not isinstance(session_id, str) or not session_id:
        return False
    stamp = time.time() if now is None else now
    store = _store(folder)
    entry = (store._read_checked if strict else store._read)(FILE, KEY).get("session:" + session_id)
    if not isinstance(entry, dict) or stamp - float(entry.get("at") or 0) > SESSION_TTL_S:
        return False
    return note in (entry.get("notes") or [entry.get("note")])


def note_for(text: Any, folder: Optional[Path] = None, *, now: Optional[float] = None, session_id: Any = None) -> Optional[str]:
    """The notes left for a message with this text, and for its session, while they last; None when there are none."""
    stamp = time.time() if now is None else now
    table = _store(folder)._read(FILE, KEY)
    found: list[str] = []
    if isinstance(session_id, str) and session_id:
        found += _texts(table.get("session:" + session_id), SESSION_TTL_S, stamp)
    if isinstance(text, str) and text.strip():
        found += [t for t in _texts(table.get(digest(text)), TTL_S, stamp) if t not in found]
    return "\n\n".join(found) or None


def _bot() -> str:
    try:
        from hermes_cli.profiles import get_active_profile_name

        name = get_active_profile_name()
        return name if isinstance(name, str) and name else "default"
    except Exception:  # noqa: BLE001
        return "default"


def pre_llm_call(**kwargs: Any) -> Optional[dict[str, str]]:
    try:
        mark_ready(_bot())
    except Exception:  # noqa: BLE001 - the apps then keep adding their line
        logger.debug("pluk_notify: the turn notes could not be marked ready", exc_info=True)
    try:
        note = note_for(kwargs.get("user_message"), session_id=kwargs.get("session_id"))
    except Exception:  # noqa: BLE001 - a note that can't be read is no note
        logger.debug("pluk_notify: a turn note could not be read", exc_info=True)
        note = ""
    voice = VOICE_MESSAGE_NOTE if is_voice_message(kwargs.get("user_message")) else ""
    try:
        # a scheduled job's turn reads what the user asked to keep in mind (keep_in_mind.py)
        from . import keep_in_mind

        kept = keep_in_mind.context_for(kwargs.get("session_id"))
    except Exception:  # noqa: BLE001
        kept = ""
    try:
        # "where is the theme setting?": the apps' places, with their pluk://open links (app_places.py)
        from . import app_places

        places = app_places.context_for(kwargs.get("user_message"))
    except Exception:  # noqa: BLE001
        places = ""
    try:
        # the user's answers to this agent's question forms, new since its last turn here (question_forms.py)
        from . import question_forms

        answers = question_forms.context_for(kwargs.get("session_id"), kwargs.get("user_message"),
                                             turn_id=kwargs.get("turn_id"))
    except Exception:  # noqa: BLE001
        answers = ""
    both = "\n\n".join(x for x in (note, voice, kept, places, answers) if x)
    return {"context": both} if both else None


def post_llm_call(**kwargs: Any) -> None:
    """The turn replied: the form answers it was given are processed (question_forms.py)."""
    try:
        from . import question_forms

        question_forms.turn_ended(kwargs.get("session_id"), kwargs.get("turn_id"), True)
    except Exception:  # noqa: BLE001
        logger.debug("pluk_notify: question form answers could not be settled", exc_info=True)


def on_session_end(**kwargs: Any) -> None:
    """A turn that failed or was stopped gives its form answers back for the next turn; one that replied had them
    processed by post_llm_call already."""
    try:
        from . import question_forms

        replied = (not kwargs.get("interrupted") and kwargs.get("failed") is not True
                   and (bool(kwargs.get("completed")) or kwargs.get("failed") is False))
        question_forms.turn_ended(kwargs.get("session_id"), kwargs.get("turn_id"), replied)
    except Exception:  # noqa: BLE001
        logger.debug("pluk_notify: question form answers could not be settled", exc_info=True)


def register(ctx: Any) -> bool:
    global hooked
    try:
        ctx.register_hook("pre_llm_call", pre_llm_call)
        hooked = True
        try:
            mark_ready(_bot())
        except Exception:  # noqa: BLE001 - the first turn does it
            logger.debug("pluk_notify: the turn notes could not be marked ready", exc_info=True)
    except Exception:  # noqa: BLE001 - an older Hermes without this hook: the apps keep adding the line themselves
        logger.info("pluk_notify: this Hermes has no pre_llm_call hook for turn notes")
        return False
    # A form answer given to a turn is settled when the turn ends (question_forms.turn_ended).
    for name, function in (("post_llm_call", post_llm_call), ("on_session_end", on_session_end)):
        try:
            ctx.register_hook(name, function)
        except Exception:  # noqa: BLE001 - then a reservation runs out after RESERVED_FOR_S
            logger.info("pluk_notify: this Hermes has no %s hook for question forms", name)
    return True
