"""Question forms: an agent asks the user a question that is answered later, from the phone (docs/FORMULAIRES_QUESTIONS.md).

An agent's pluk_question_form tool sends a form to its own conversation: a question, its options and how to answer
(one choice, several, free words, or one choice with an optional comment). The user gets a notification, answers on the
phone when they like, and the answer comes back to the agent: given to its next turn in that conversation (the
pre_llm_call hook below), and readable at any time with the tool's `status` and `list`.

PLUK only carries the question and the answer. What the answer means for the agent's own work (a story's lore kept in
the user's notes, for example) stays the agent's: nothing here keeps or reads it.

One file per host in the plugin's folder (question_forms.json), under the store's lock shared by every Hermes process.
Answering is idempotent: the app gives each answer its own id, a retry with the same id gets the same answer back, and a
second different answer to an answered form is refused (409). Nothing here runs unless a tool is called or a route is
asked: no thread, no timer; a form's time limit is checked whenever it is read.
"""

from __future__ import annotations

import json
import logging
import re
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

logger = logging.getLogger("hermes.plugins.pluk_notify")

FILE = "question_forms.json"
KEY = "forms"
TOOL = "pluk_question_form"

MODES = ("single_choice", "multiple_choice", "free_text", "single_choice_comment")
CHOICE_MODES = ("single_choice", "multiple_choice", "single_choice_comment")
STATUSES = ("pending", "answered", "expired", "cancelled")
# Where an answer stands with the agent, apart from the form's own status (which stays "answered"):
#   pending   - answered, not given to the agent yet;
#   reserved  - given to the agent's turn under way (every model call of that turn gets it again);
#   processed - that turn ended with a reply: the answer is history now, read with status or list, never "new" again.
# A turn that fails or is stopped puts its answers back to pending, so nothing is lost.
DELIVERY = ("pending", "reserved", "processed")
LIST_DELIVERY = ("all", "unprocessed", "processed")
# A turn that never said how it ended (a crash) gives its answers back after this long.
RESERVED_FOR_S = 6 * 3600

MAX_TITLE = 80
MAX_QUESTION = 500
MAX_DESCRIPTION = 800
MAX_NOTE = 300
MAX_OPTIONS = 12
MAX_OPTION_LABEL = 120
MAX_OPTION_DETAIL = 240
MAX_ANSWER_TEXT = 2000
MAX_PROGRESS = 100
MAX_OPEN = 100
MAX_EXPIRY_DAYS = 30
# An answered, expired or cancelled form stays this long (the agent may still read it), then goes.
KEEP_CLOSED_S = 30 * 86400
MAX_REPORTED_IN_TURN = 8

_FORM_ID = re.compile(r"^qf_[0-9a-f]{20}$")
_ANSWER_ID = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
_OPTION_ID = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")
_SESSION = re.compile(r"^[A-Za-z0-9_\-:.]{1,256}$")
_PROFILE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

# Something that looks like a credential: never kept in a form, nor shown on a phone.
_SECRETS = [
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"\b(?:sk|pk|rk)-[A-Za-z0-9_-]{16,}"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{30,}"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"),
    re.compile(r"\b(?:password|passwd|mot de passe|api[_ -]?key|secret|token)\s*[:=]\s*\S{6,}", re.IGNORECASE),
]


class FormError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def looks_secret(text: str) -> bool:
    return any(p.search(text) for p in _SECRETS)


def _folder(folder: Optional[Path]) -> Path:
    if folder is not None:
        return Path(folder)
    from .store import data_dir

    return data_dir()


def _update(folder: Optional[Path], change: Callable[[dict[str, Any]], Any]) -> Any:
    from .store import Store

    return Store(_folder(folder))._update(FILE, KEY, change)


def _words(value: Any, name: str, maximum: int, *, required: bool = False) -> str:
    if value is None or value == "":
        if required:
            raise FormError(f"`{name}` is empty")
        return ""
    if not isinstance(value, str):
        raise FormError(f"`{name}` must be text")
    text = _CONTROL.sub(" ", value).replace("\r\n", "\n").strip()
    if required and not text:
        raise FormError(f"`{name}` is empty")
    if len(text) > maximum:
        raise FormError(f"`{name}` is longer than {maximum} characters")
    if looks_secret(text):
        raise FormError(f"`{name}` looks like it holds a password or a key: never put one in a form")
    return text


def _iso(stamp: Optional[float]) -> Optional[str]:
    if stamp is None:
        return None
    return datetime.fromtimestamp(stamp, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_expiry(value: Any, now: float) -> Optional[float]:
    """None/"" for none; a number of hours (0 < h <= 30 days); or an ISO date-time, in the future, within 30 days."""
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise FormError("`expires_at` must be a date-time or a number of hours")
    if isinstance(value, (int, float)):
        hours = float(value)
        if not 0 < hours <= MAX_EXPIRY_DAYS * 24:
            raise FormError(f"`expires_at` in hours must be between 0 and {MAX_EXPIRY_DAYS * 24}")
        return now + hours * 3600
    if not isinstance(value, str):
        raise FormError("`expires_at` must be a date-time or a number of hours")
    text = value.strip().replace("Z", "+00:00")
    try:
        moment = datetime.fromisoformat(text)
    except ValueError as error:
        raise FormError("`expires_at` must be an ISO date-time such as 2027-01-31T18:00:00Z") from error
    stamp = moment.timestamp() if moment.tzinfo else moment.replace(tzinfo=timezone.utc).timestamp()
    if stamp <= now:
        raise FormError("`expires_at` is already past")
    if stamp - now > MAX_EXPIRY_DAYS * 86400:
        raise FormError(f"`expires_at` is more than {MAX_EXPIRY_DAYS} days away")
    return stamp


def _options(value: Any, mode: str) -> list[dict[str, str]]:
    if mode not in CHOICE_MODES:
        if value not in (None, []):
            raise FormError("a free_text form has no options")
        return []
    if not isinstance(value, list) or not value:
        raise FormError("a choice form needs options")
    if len(value) > MAX_OPTIONS:
        raise FormError(f"at most {MAX_OPTIONS} options")
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for n, raw in enumerate(value):
        if isinstance(raw, str):
            raw = {"label": raw}
        if not isinstance(raw, dict):
            raise FormError("each option is a label, or {id, label, detail?}")
        label = _words(raw.get("label"), "option label", MAX_OPTION_LABEL, required=True)
        ident = raw.get("id")
        if ident is None or ident == "":
            ident = f"o{n + 1}"
        if not isinstance(ident, str) or not _OPTION_ID.match(ident):
            raise FormError("an option id is 1 to 40 lowercase letters, digits, - or _")
        if ident in seen:
            raise FormError(f"two options have the id `{ident}`")
        seen.add(ident)
        option = {"id": ident, "label": label}
        detail = _words(raw.get("detail"), "option detail", MAX_OPTION_DETAIL)
        if detail:
            option["detail"] = detail
        out.append(option)
    if len({o["label"].casefold() for o in out}) != len(out):
        raise FormError("two options have the same label")
    if len(out) < 2 and mode != "single_choice_comment":
        raise FormError("a choice form needs at least two options")
    return out


def _progress(current: Any, total: Any) -> Optional[dict[str, int]]:
    if current in (None, "") and total in (None, ""):
        return None
    if isinstance(current, bool) or isinstance(total, bool) or not isinstance(current, int) or not isinstance(total, int):
        raise FormError("`progress_current` and `progress_total` must both be whole numbers")
    if not (1 <= total <= MAX_PROGRESS and 1 <= current <= total):
        raise FormError(f"progress must be 1 <= current <= total <= {MAX_PROGRESS}")
    return {"current": current, "total": total}


def _expire(form: dict[str, Any], now: float) -> None:
    if form.get("status") == "pending" and isinstance(form.get("expires_at"), (int, float)) and form["expires_at"] <= now:
        form["status"] = "expired"
        form["closed_at"] = form["expires_at"]
        form.setdefault("history", []).append({"event": "question_form.expired", "at": form["expires_at"]})


def _prune(table: dict[str, Any], now: float) -> None:
    for key, form in list(table.items()):
        if not isinstance(form, dict):
            table.pop(key, None)
            continue
        _expire(form, now)
        if form.get("status") != "pending" and now - float(form.get("closed_at") or form.get("created") or 0) > KEEP_CLOSED_S:
            table.pop(key, None)


def shown(form: dict[str, Any], *, for_agent: bool = False) -> dict[str, Any]:
    """A form as the app and the agent read it: no internal bookkeeping."""
    out: dict[str, Any] = {
        "type": "question_form", "id": form["id"], "profile": form.get("profile", "default"),
        "conversation_id": form.get("session_id", ""), "sender": form.get("sender", ""),
        "title": form.get("title", ""), "question": form["question"], "response_mode": form["mode"],
        "options": [dict(o) for o in form.get("options", [])], "status": form["status"],
        "created_at": _iso(form.get("created")), "expires_at": _iso(form.get("expires_at")),
    }
    for key in ("description", "note"):
        if form.get(key):
            out[key] = form[key]
    if form.get("progress"):
        out["progress"] = dict(form["progress"])
    answer = form.get("answer")
    if isinstance(answer, dict):
        out["answer"] = {
            "id": answer["id"], "selected_options": list(answer.get("selected", [])),
            "selected_labels": [o["label"] for o in form.get("options", []) if o["id"] in answer.get("selected", [])],
            "free_text": answer.get("text") or None, "answered_at": _iso(answer.get("at")), "user_id": answer.get("user", "user"),
        }
    if form["status"] in ("expired", "cancelled"):
        out["closed_at"] = _iso(form.get("closed_at"))
    if form["status"] == "answered":
        out["delivery_status"] = delivery_of(form)["status"]
        if delivery_of(form).get("processed_at"):
            out["processed_at"] = _iso(delivery_of(form)["processed_at"])
    if not for_agent:
        out["opened"] = bool(form.get("opened_at"))
    return out


def create(*, profile: str, session_id: str, title: Any, question: Any, response_mode: Any = "single_choice",
           options: Any = None, description: Any = None, note: Any = None, progress_current: Any = None,
           progress_total: Any = None, expires_at: Any = None, folder: Optional[Path] = None,
           now: Optional[float] = None) -> dict[str, Any]:
    stamp = time.time() if now is None else now
    if not isinstance(profile, str) or not _PROFILE.match(profile):
        raise FormError("no agent to send from")
    if not isinstance(session_id, str) or not _SESSION.match(session_id):
        raise FormError("no conversation to send to: a form is sent from inside a conversation")
    mode = response_mode if response_mode not in (None, "") else "single_choice"
    if mode not in MODES:
        raise FormError("`response_mode` must be " + ", ".join(MODES))
    form = {
        "id": "qf_" + uuid.uuid4().hex[:20], "profile": profile, "session_id": session_id, "sender": profile,
        "title": _words(title, "title", MAX_TITLE), "question": _words(question, "question", MAX_QUESTION, required=True),
        "description": _words(description, "description", MAX_DESCRIPTION), "note": _words(note, "note", MAX_NOTE),
        "mode": mode, "options": _options(options, mode), "progress": _progress(progress_current, progress_total),
        "status": "pending", "created": stamp, "expires_at": parse_expiry(expires_at, stamp),
        "history": [{"event": "question_form.created", "at": stamp}],
    }

    def add(table: dict[str, Any]) -> dict[str, Any]:
        _prune(table, stamp)
        if sum(1 for f in table.values() if f.get("status") == "pending") >= MAX_OPEN:
            raise FormError("too many forms wait for an answer already", 409)
        table[form["id"]] = form
        return shown(form, for_agent=True)

    return _update(folder, add)


def _check_answer(form: dict[str, Any], selected: Any, text: Any) -> tuple[list[str], str]:
    mode = form["mode"]
    ids = [o["id"] for o in form.get("options", [])]
    if selected is None:
        selected = []
    if not isinstance(selected, list) or not all(isinstance(s, str) for s in selected):
        raise FormError("`selected_options` must be a list of option ids")
    if len(set(selected)) != len(selected):
        raise FormError("an option is chosen twice")
    if any(s not in ids for s in selected):
        raise FormError("an option that the form does not have")
    words = ""
    if text not in (None, ""):
        if not isinstance(text, str):
            raise FormError("`free_text` must be text")
        words = _CONTROL.sub(" ", text).strip()
        if len(words) > MAX_ANSWER_TEXT:
            raise FormError(f"the answer is longer than {MAX_ANSWER_TEXT} characters")
    if mode == "single_choice":
        if len(selected) != 1:
            raise FormError("choose one option")
        if words:
            raise FormError("this form takes no words")
    elif mode == "single_choice_comment":
        if len(selected) != 1:
            raise FormError("choose one option")
    elif mode == "multiple_choice":
        if not selected:
            raise FormError("choose at least one option")
        if words:
            raise FormError("this form takes no words")
    elif mode == "free_text":
        if selected:
            raise FormError("this form has no options")
        if not words:
            raise FormError("write an answer")
    return selected, words


def answer(form_id: Any, answer_id: Any, selected: Any = None, text: Any = None, *, user: str = "user",
           folder: Optional[Path] = None, now: Optional[float] = None) -> tuple[dict[str, Any], bool]:
    """Records the user's answer. Returns (the form, whether it was new). A retry with the same answer id gets the
    same form back; another answer to an answered form is refused (409), as is one to a closed form (410)."""
    if not isinstance(form_id, str) or not _FORM_ID.match(form_id):
        raise FormError("no such form", 404)
    if not isinstance(answer_id, str) or not _ANSWER_ID.match(answer_id):
        raise FormError("`answer_id` must be 8 to 64 letters, digits, - or _")
    stamp = time.time() if now is None else now

    def put(table: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        _prune(table, stamp)
        form = table.get(form_id)
        if not isinstance(form, dict):
            raise FormError("no such form", 404)
        given = form.get("answer")
        if isinstance(given, dict):
            if given.get("id") == answer_id:
                return shown(form), False
            raise FormError("this form was answered already", 409)
        if form["status"] == "expired":
            raise FormError("this form expired", 410)
        if form["status"] == "cancelled":
            raise FormError("the agent took this form back", 410)
        chosen, words = _check_answer(form, selected, text)
        form["answer"] = {"id": answer_id, "selected": chosen, "text": words, "at": stamp, "user": user[:40]}
        form["status"] = "answered"
        form["closed_at"] = stamp
        form["delivery"] = {"status": "pending", "attempts": 0}
        form.pop("reported", None)
        form.setdefault("history", []).append({"event": "question_form.submitted", "at": stamp})
        logger.info("pluk_notify: question form %s answered (%s)", form_id, answer_id)
        return shown(form), True

    return _update(folder, put)


def opened(form_id: Any, *, folder: Optional[Path] = None, now: Optional[float] = None) -> bool:
    if not isinstance(form_id, str) or not _FORM_ID.match(form_id):
        return False
    stamp = time.time() if now is None else now

    def mark(table: dict[str, Any]) -> bool:
        form = table.get(form_id)
        if not isinstance(form, dict) or form.get("opened_at"):
            return False
        form["opened_at"] = stamp
        form.setdefault("history", []).append({"event": "question_form.opened", "at": stamp})
        return True

    return bool(_update(folder, mark))


def cancel(form_id: Any, profile: str, *, folder: Optional[Path] = None, now: Optional[float] = None) -> dict[str, Any]:
    """The agent that sent a pending form takes it back; only that agent."""
    if not isinstance(form_id, str) or not _FORM_ID.match(form_id):
        raise FormError("no such form", 404)
    stamp = time.time() if now is None else now

    def drop(table: dict[str, Any]) -> dict[str, Any]:
        _prune(table, stamp)
        form = table.get(form_id)
        if not isinstance(form, dict) or form.get("profile") != profile:
            raise FormError("no such form", 404)
        if form["status"] != "pending":
            raise FormError(f"this form is {form['status']} already", 409)
        form["status"] = "cancelled"
        form["closed_at"] = stamp
        form.setdefault("history", []).append({"event": "question_form.cancelled", "at": stamp})
        return shown(form, for_agent=True)

    return _update(folder, drop)


def get(form_id: Any, *, profile: Optional[str] = None, folder: Optional[Path] = None, now: Optional[float] = None,
        for_agent: bool = False) -> dict[str, Any]:
    """One form; with [profile], only if that agent sent it (an agent never reads another agent's forms)."""
    if not isinstance(form_id, str) or not _FORM_ID.match(form_id):
        raise FormError("no such form", 404)
    stamp = time.time() if now is None else now

    def read(table: dict[str, Any]) -> dict[str, Any]:
        _prune(table, stamp)
        form = table.get(form_id)
        if not isinstance(form, dict) or (profile is not None and form.get("profile") != profile):
            raise FormError("no such form", 404)
        return shown(form, for_agent=for_agent)

    return _update(folder, read)


def listed(*, profile: Optional[str] = None, session_id: Optional[str] = None, status: Optional[str] = None,
           delivery: Optional[str] = None, folder: Optional[Path] = None, now: Optional[float] = None,
           for_agent: bool = False) -> list[dict[str, Any]]:
    """The forms, oldest first. [delivery]: "unprocessed" keeps only answers the agent has not had yet, "processed"
    only those it had, "all" (or None) everything."""
    stamp = time.time() if now is None else now
    if status is not None and status not in STATUSES:
        raise FormError("`status` must be " + ", ".join(STATUSES))
    if delivery is not None and delivery not in LIST_DELIVERY:
        raise FormError("`delivery` must be " + ", ".join(LIST_DELIVERY))

    def wanted(form: dict[str, Any]) -> bool:
        if delivery in (None, "all"):
            return True
        if form.get("status") != "answered":
            return False
        done = delivery_of(form)["status"] == "processed"
        return done if delivery == "processed" else not done

    def read(table: dict[str, Any]) -> list[dict[str, Any]]:
        _prune(table, stamp)
        rows = [f for f in table.values() if isinstance(f, dict)
                and (profile is None or f.get("profile") == profile)
                and (session_id is None or f.get("session_id") == session_id)
                and (status is None or f.get("status") == status) and wanted(f)]
        rows.sort(key=lambda f: (f.get("created") or 0, (f.get("progress") or {}).get("current", 0)))
        return [shown(f, for_agent=for_agent) for f in rows]

    return _update(folder, read)


def _turn_key(user_message: Any, turn_id: Any = None) -> str:
    """The turn, by Hermes' own turn id. Only an older Hermes without it falls back to the message's text, and a message
    without text (a picture, a file) then gets a key of its own, so it can never pass for an earlier turn."""
    import hashlib

    if isinstance(turn_id, str) and turn_id.strip():
        return "t:" + turn_id.strip()[:128]
    text = user_message if isinstance(user_message, str) else ""
    if not text.strip():
        import uuid

        return "u:" + uuid.uuid4().hex
    return "m:" + hashlib.sha256(text.strip().encode("utf-8")).hexdigest()[:24]


def delivery_of(form: dict[str, Any]) -> dict[str, Any]:
    """Where the form's answer stands with the agent. An answer kept by an older plugin (a "reported" mark, no
    "delivery") is moved over once: told already means processed, never told means pending."""
    found = form.get("delivery")
    if isinstance(found, dict) and found.get("status") in DELIVERY:
        return found
    told = form.pop("reported", None)
    if told:
        at = form.get("reported_at") or (form.get("answer") or {}).get("at")
        made = {"status": "processed", "processed_at": at, "processed_by": "before-0.7.3", "attempts": 1}
    else:
        made = {"status": "pending", "attempts": 0}
    form.pop("reported_at", None)
    form["delivery"] = made
    return made


def take_unreported(session_id: Any, user_message: Any = None, *, turn_id: Any = None, folder: Optional[Path] = None,
                    now: Optional[float] = None) -> list[dict[str, Any]]:
    """The answers of this conversation the agent has not had yet, reserved for this turn under the plugin's lock: two
    calls at once can't both take one. The same turn gets them again (each model call of a turn); another turn does
    not, until this one ends badly (release) or never says how it ended (RESERVED_FOR_S)."""
    if not isinstance(session_id, str) or not _SESSION.match(session_id):
        return []
    stamp = time.time() if now is None else now
    turn = _turn_key(user_message, turn_id)

    def take(table: dict[str, Any]) -> list[dict[str, Any]]:
        _prune(table, stamp)
        out = []
        for form in sorted(table.values(), key=lambda f: f.get("created") or 0):
            if not isinstance(form, dict) or form.get("session_id") != session_id or form.get("status") != "answered":
                continue
            state = delivery_of(form)
            if state["status"] == "processed":
                continue
            if state["status"] == "reserved" and state.get("turn") != turn \
                    and stamp - float(state.get("reserved_at") or 0) < RESERVED_FOR_S:
                continue  # another turn has it right now
            if len(out) >= MAX_REPORTED_IN_TURN:
                break
            if not (state["status"] == "reserved" and state.get("turn") == turn):
                state.update(status="reserved", turn=turn, reserved_at=stamp, attempts=int(state.get("attempts") or 0) + 1)
                form.setdefault("history", []).append({"event": "question_form.given_to_agent", "at": stamp})
                logger.info("pluk_notify: question form %s given to the agent (attempt %s)", form["id"], state["attempts"])
            out.append(shown(form, for_agent=True))
        return out

    return _update(folder, take)


def turn_ended(session_id: Any, turn_id: Any, answered: bool, *, folder: Optional[Path] = None,
               now: Optional[float] = None) -> int:
    """The turn that had answers ended: with a reply, they are processed (history from now on); failed or stopped,
    they go back to pending for the next turn. Only that turn's own reservations change. Returns how many changed."""
    if not isinstance(session_id, str) or not _SESSION.match(session_id) or not isinstance(turn_id, str) or not turn_id.strip():
        return 0
    stamp = time.time() if now is None else now
    turn = _turn_key(None, turn_id)

    def settle(table: dict[str, Any]) -> int:
        changed = 0
        for form in table.values():
            if not isinstance(form, dict) or form.get("session_id") != session_id or form.get("status") != "answered":
                continue
            state = delivery_of(form)
            if state["status"] != "reserved" or state.get("turn") != turn:
                continue
            if answered:
                state.update(status="processed", processed_at=stamp, processed_by=turn)
                state.pop("last_error", None)
                form.setdefault("history", []).append({"event": "question_form.processed", "at": stamp})
                logger.info("pluk_notify: question form %s processed", form["id"])
            else:
                state.update(status="pending", last_error="the turn did not end with a reply")
                form.setdefault("history", []).append({"event": "question_form.delivery_failed", "at": stamp})
                logger.info("pluk_notify: question form %s goes back to pending (the turn failed)", form["id"])
            state.pop("turn", None)
            state.pop("reserved_at", None)
            changed += 1
        return changed

    return _update(folder, settle)


def context_for(session_id: Any, user_message: Any = None, *, turn_id: Any = None, folder: Optional[Path] = None,
                now: Optional[float] = None) -> str:
    """The note given to the agent's next turn in this conversation: the new answers to its forms, once."""
    try:
        answers = take_unreported(session_id, user_message, turn_id=turn_id, folder=folder, now=now)
    except Exception:  # noqa: BLE001 - a store that can't be read gives nothing
        logger.debug("pluk_notify: question form answers could not be read", exc_info=True)
        return ""
    if not answers:
        return ""
    lines = ["(Nouvelles réponses de l'utilisateur à tes formulaires PLUK, données une seule fois : si tu revois ce "
             "message plus haut dans la conversation, c'est l'historique, pas une nouvelle réponse. Intègre-les à ton "
             "travail ; action=status les relit quand tu veux :"]
    for f in answers:
        a = f.get("answer") or {}
        step = f" [{f['progress']['current']}/{f['progress']['total']}]" if f.get("progress") else ""
        said = " ; ".join(a.get("selected_labels") or [])
        if a.get("free_text"):
            said = (said + " — " if said else "") + a["free_text"]
        lines.append(f"- {f['id']}{step} « {f['question']} » : {said}")
    return "\n".join(lines) + ")"


def push_event(form: dict[str, Any], now: Optional[float] = None) -> dict[str, Any]:
    """The notification for a new form: who asks and the question; tapping opens its conversation."""
    from . import events

    who = form.get("sender") or form.get("profile") or ""
    step = f" ({form['progress']['current']}/{form['progress']['total']})" if form.get("progress") else ""
    expires = None
    if form.get("expires_at"):
        try:
            expires = int(datetime.fromisoformat(str(form["expires_at"]).replace("Z", "+00:00")).timestamp())
        except ValueError:
            expires = None
    return events.build(
        events.FORM, identifier=events.event_id("form", form["id"]), profile=form.get("profile", "default"),
        session_id=form.get("conversation_id", ""), title=(form.get("title") or who) + step, body=form["question"],
        request_id=form["id"], expires=expires, now=now,
    )


def closed_event(form: dict[str, Any], now: Optional[float] = None) -> dict[str, Any]:
    """A quiet push: the form was answered or taken back, its notification goes off every phone."""
    from . import events

    return events.build(events.FORM_CLOSED, identifier=events.event_id("form-closed", form["id"], form.get("status")),
                        profile=form.get("profile", "default"), session_id=form.get("conversation_id", ""),
                        request_id=form["id"], now=now)


# ------------------------------------------------------------ the agent's tool

DESCRIPTION = (
    "Ask the user a question they answer later from their phone (PLUK Island), as a small form: one choice, several "
    "choices, their own words, or one choice with an optional comment. Use it when a decision is the user's and can wait "
    "(a story choice, a design choice, an option between plans), not when you need the answer to go on right now (then "
    "just ask in your reply). action=send sends one form to this conversation and returns its id at once: do not wait for "
    "the answer. Each answer is given to you once, at your next turn in this conversation; after that it is history "
    "(delivery_status processed). action=status reads one form by id at any time, action=list the forms of this "
    "conversation with their answers (delivery=unprocessed for the answers you have not had yet), action=cancel takes "
    "back a form not answered yet. For a series of questions, send each with progress_current and progress_total (1/8, 2/8…). Keep the "
    "question short and clear; never put a password, key or token in a form. PLUK keeps only the question and the "
    "answer: record what the answer decides in your own place (notes, files), as you always do."
)

SCHEMA: dict[str, Any] = {
    "name": TOOL,
    "description": DESCRIPTION,
    "parameters": {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["send", "status", "list", "cancel"]},
            "title": {"type": "string", "description": f"A short title for the series or the subject (send), up to {MAX_TITLE} characters."},
            "question": {"type": "string", "description": f"The question (send), up to {MAX_QUESTION} characters."},
            "description": {"type": "string", "description": "Optional context shown under the question (send)."},
            "note": {"type": "string", "description": "Optional short note or reminder shown apart (send)."},
            "response_mode": {"type": "string", "enum": list(MODES), "description": "How to answer (send); single_choice when left out."},
            "options": {
                "type": "array", "description": f"The choices (send, choice modes), 2 to {MAX_OPTIONS}.",
                "items": {"type": "object", "properties": {
                    "id": {"type": "string", "description": "A short id in lowercase (optional)."},
                    "label": {"type": "string"}, "detail": {"type": "string", "description": "One optional line under the label."},
                }, "required": ["label"]},
            },
            "progress_current": {"type": "integer", "description": "This question's number in a series (send)."},
            "progress_total": {"type": "integer", "description": "How many questions the series has (send)."},
            "expires_at": {"type": "string", "description": "Optional ISO date-time after which the form can no longer be answered (send)."},
            "id": {"type": "string", "description": "The form's id (status, cancel)."},
            "status": {"type": "string", "enum": list(STATUSES), "description": "Only forms in this state (list)."},
            "delivery": {"type": "string", "enum": list(LIST_DELIVERY),
                         "description": "Answers you have not had yet (unprocessed), had already (processed), or all (list; all when left out)."},
        },
        "required": ["action"],
    },
}


def handler(args: Any, *, profile: str, session_id: Any = None, enqueue: Optional[Callable[[dict[str, Any]], Any]] = None,
            folder: Optional[Path] = None, now: Optional[float] = None) -> str:
    try:
        args = args if isinstance(args, dict) else {}
        action = args.get("action")
        session = str(session_id or "")
        if action == "send":
            form = create(profile=profile, session_id=session, title=args.get("title"), question=args.get("question"),
                          response_mode=args.get("response_mode"), options=args.get("options"),
                          description=args.get("description"), note=args.get("note"),
                          progress_current=args.get("progress_current"), progress_total=args.get("progress_total"),
                          expires_at=args.get("expires_at"), folder=folder, now=now)
            delivered = False
            if enqueue is not None:
                try:
                    enqueue(push_event(form, now))
                    delivered = True
                    _note(form["id"], "question_form.delivered", folder, now)
                except Exception:  # noqa: BLE001 - the form is kept; the app finds it when the conversation opens
                    logger.info("pluk_notify: a question form's notification was not queued", exc_info=True)
            return json.dumps({"ok": True, "id": form["id"], "status": form["status"], "notified": delivered,
                               "note": "Sent. Do not wait: the answer comes at your next turn here, or with action=status."},
                              ensure_ascii=False)
        if action == "status":
            return json.dumps({"ok": True, "form": _for_agent(get(args.get("id"), profile=profile, folder=folder, now=now, for_agent=True))},
                              ensure_ascii=False)
        if action == "list":
            rows = listed(profile=profile, session_id=session or None, status=args.get("status") or None,
                          delivery=args.get("delivery") or None, folder=folder, now=now, for_agent=True)
            return json.dumps({"ok": True, "forms": [_for_agent(f) for f in rows[-50:]]}, ensure_ascii=False)
        if action == "cancel":
            form = cancel(args.get("id"), profile, folder=folder, now=now)
            if enqueue is not None:
                try:
                    enqueue(closed_event(form, now))
                except Exception:  # noqa: BLE001
                    pass
            return json.dumps({"ok": True, "id": form["id"], "status": form["status"]}, ensure_ascii=False)
        return json.dumps({"ok": False, "error": "action must be send, status, list or cancel"})
    except FormError as error:
        return json.dumps({"ok": False, "error": str(error)}, ensure_ascii=False)


def _note(form_id: str, event: str, folder: Optional[Path], now: Optional[float]) -> None:
    stamp = time.time() if now is None else now

    def add(table: dict[str, Any]) -> None:
        form = table.get(form_id)
        if isinstance(form, dict):
            form.setdefault("history", []).append({"event": event, "at": stamp})

    _update(folder, add)


def _for_agent(form: dict[str, Any]) -> dict[str, Any]:
    """What the agent needs of a form: its state and the answer; nothing else of the app's."""
    out = {k: form[k] for k in ("id", "title", "question", "response_mode", "status", "delivery_status", "processed_at", "created_at", "expires_at", "progress", "answer", "closed_at") if k in form and form[k] is not None}
    if "options" in form:
        out["options"] = form["options"]
    return out


def register(ctx: Any, enqueue: Callable[[dict[str, Any]], Any]) -> None:
    if not hasattr(ctx, "register_tool"):
        return
    try:
        mine = str(ctx.profile_name or "default")
    except Exception:  # noqa: BLE001
        mine = "default"

    def bound(args: Any = None, session_id: Any = None, **_: Any) -> str:
        return handler(args, profile=mine, session_id=session_id, enqueue=enqueue)

    tool = {"name": TOOL, "toolset": "pluk", "schema": SCHEMA, "handler": bound}
    try:
        ctx.register_tool(**tool, description=DESCRIPTION, emoji="\U0001F4DD")
    except TypeError:  # a Hermes without the display fields
        ctx.register_tool(**tool)
