# PLUK Island's own part of Pulse, which is taken from Hermes Conduit's notifier plugin (hermes-conduit-notifier v0.238.1).
# MIT License, Copyright (c) 2026 Hermes Conduit contributors: see LICENSE-CONDUIT in this folder. Written for PLUK Island.
"""What Pulse held back, and what it drops for good (PLUK Island, docs/PLAN_VEILLE_2026-12-19.md lot 2).

Two small things, kept in Pulse's settings table like its other lists:

- **The journal of silence.** "What it left out" listed only what reports
  weighed and left out. Pulse also keeps quiet in other ways: a follow-up
  that waits and checks again on a later day, a reminder held because the
  day's reminders are used up, a message held by the daily cap
  (pulse_hours.daily_cap), and what the night or a quiet day held. Each of
  those is ``note``d here under a key (one entry per follow-up, report slot
  or place pick: the latest word wins), and ``entries`` gives them to
  pulse_control.left_out in the shape the apps already read, with a
  negative id (never a candidate's, so an older app's "Bring up" on one is
  refused, not mistaken for another) and ``can_bring_up`` false.

- **"Never this subject".** From a card's menu the user can drop its
  subject for good. The subject is kept as a few keywords (``keywords``);
  what matches them (``matches``) is kept out of reports, random looks and
  look aheads (pulse_candidates.decide) and follow-ups
  (pulse_followup.mute). The list is shown in Pulse's settings, where an
  entry can be removed.

Nothing here may break Pulse: every write is a best effort (``note`` swallows
its own failures).
"""

from __future__ import annotations

import logging
import re
import time
import unicodedata
from datetime import datetime, tzinfo
from typing import Any, Optional

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------- the journal

SILENCES = "silences"
SILENCE_NEXT = "silences_next_id"
# What held it (an entry's ``decision``).
WAITING = "waiting"  # a follow-up's check found nothing yet: it looks again at ``next_at``
HELD = "held"  # a reminder held: the day's reminders were used (pulse_followup._hold_reminder)
CAPPED = "capped"  # the day's cap on Pulse's messages was reached (pulse_hours.daily_cap)
NIGHT = "night"  # it came up at night: held until morning, or for the brief
QUIET = "quiet"  # a quiet day or spell (pulse_quiet)
TIMED = "timed"  # held for a better time of day (pulse_hours.timing)
DECISIONS = (WAITING, HELD, CAPPED, NIGHT, QUIET, TIMED)
# Which part of Pulse held it (an entry's "from").
FOLLOWUP, REPORT, MOMENT = "followup", "report", "moment"
# How long an entry is kept, and shown once its time has passed.
KEEP_S = 30 * 86400.0
SHOWN_S = 86400.0
MAX_KEPT = 300
TEXT_LIMIT = 600
SWAP_TRIES = 5


def _entries_map(pulse_store: Any) -> dict[str, dict]:
    value = pulse_store.get(SILENCES)
    return {key: entry for key, entry in value.items() if isinstance(entry, dict)} if isinstance(value, dict) else {}


def _number(value: Any) -> Optional[float]:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def note(pulse_store: Any, key: str, *, decision: str, text: str, source: str, now: float,
         next_at: Optional[float] = None, kind: str = "", item_id: Optional[int] = None, profile: str = "",
         chat_id: str = "") -> None:
    """Keeps (or refreshes) the entry under ``key``. Writes only when
    something changed, so a tick that sees the same hold again writes
    nothing. Never raises."""
    try:
        _note(pulse_store, key, decision=decision, text=text, source=source, now=now, next_at=next_at, kind=kind,
              item_id=item_id, profile=profile, chat_id=chat_id)
    except Exception:  # noqa: BLE001 — the journal is never worth what it notes
        logger.debug("Pulse: couldn't note what it held", exc_info=True)


def _note(pulse_store: Any, key: str, *, decision: str, text: str, source: str, now: float,
          next_at: Optional[float], kind: str, item_id: Optional[int], profile: str, chat_id: str) -> None:
    text = " ".join(str(text or "").split())[:TEXT_LIMIT]
    if not text or decision not in DECISIONS:
        return
    for _ in range(SWAP_TRIES):
        raw = pulse_store.get(SILENCES)
        entries = _entries_map(pulse_store)
        old = entries.get(key)
        fields = {"decision": decision, "text": text, "from": source, "next_at": next_at, "kind": kind,
                  "item_id": item_id, "profile": profile, "chat_id": chat_id}
        if old is not None and all(old.get(name) == value for name, value in fields.items()):
            return
        number = int(old["id"]) if old is not None and isinstance(old.get("id"), int) else None
        if number is None:
            counter = pulse_store.get(SILENCE_NEXT)
            number = counter if isinstance(counter, int) and not isinstance(counter, bool) and counter > 0 else 1
            if not pulse_store.swap(SILENCE_NEXT, counter, number + 1):
                continue
        entries[key] = {**fields, "id": number, "at": now}
        kept = sorted(((key_, entry) for key_, entry in entries.items()
                       if now - (_number(entry.get("at")) or 0.0) < KEEP_S),
                      key=lambda pair: -(_number(pair[1].get("at")) or 0.0))[:MAX_KEPT]
        if pulse_store.swap(SILENCES, raw, dict(kept)):
            return


def forget(pulse_store: Any, key: str) -> None:
    """Drops the entry under ``key`` (a follow-up that was told or closed)."""
    try:
        for _ in range(SWAP_TRIES):
            raw = pulse_store.get(SILENCES)
            entries = _entries_map(pulse_store)
            if key not in entries:
                return
            entries.pop(key)
            if pulse_store.swap(SILENCES, raw, entries):
                return
    except Exception:  # noqa: BLE001
        logger.debug("Pulse: couldn't drop a held entry", exc_info=True)


def followup_key(item_id: Any) -> str:
    return f"followup:{item_id}"


def why(entry: dict, zone: Optional[tzinfo]) -> str:
    """What an entry says, in plain English, for an app that words none of
    its own (the newer apps word it from ``decision`` and ``next_at``)."""
    at = _number(entry.get("next_at"))
    when = datetime.fromtimestamp(at, zone).strftime("%a %d %b %H:%M") if at is not None and zone else ""
    decision = entry.get("decision")
    if decision == WAITING:
        return f"Nothing new yet: Pulse checks again on {when}." if when else "Nothing new yet: Pulse checks again later."
    if decision == HELD:
        return f"The day's reminders were used: held until {when}." if when else "The day's reminders were used."
    if decision == CAPPED:
        return "Pulse had sent the day's most messages: held for the morning brief."
    if decision == NIGHT:
        return f"It came up at night: held until {when}." if when else "It came up at night: held for the morning."
    if decision == QUIET:
        return "A quiet time: held for the morning brief."
    if decision == TIMED:
        return f"Held until {when}, a better time for it." if when else "Held for a better time."
    return ""


def entries(pulse_store: Any, now: float, zone: Optional[tzinfo] = None) -> list[dict[str, Any]]:
    """The journal's entries the left-out list shows, newest first: those of
    the last SHOWN_S, and those still waiting for a later time; a waiting
    follow-up only while it still waits (its item open, its check "wait")."""
    out = []
    for key, entry in _entries_map(pulse_store).items():
        at = _number(entry.get("at")) or 0.0
        next_at = _number(entry.get("next_at"))
        if now - at > SHOWN_S and not (next_at is not None and next_at > now):
            continue
        if entry.get("decision") == WAITING and isinstance(entry.get("item_id"), int):
            try:
                item = pulse_store.item(entry["item_id"])
                followup = pulse_store.followup(entry["item_id"])
            except Exception:  # noqa: BLE001
                item = followup = None
            if (item is None or item.get("status") != "open" or item.get("superseded_at") is not None
                    or followup is None or followup.get("decision") != "wait"):
                continue
        if not isinstance(entry.get("id"), int):
            continue
        out.append({"id": -int(entry["id"]), "created_at": at, "kind": str(entry.get("kind") or ""),
                    "text": str(entry.get("text") or ""), "why": why(entry, zone),
                    "decision": str(entry.get("decision") or ""), "skip": "", "value": None, "learned": None,
                    "origin": "pulse", "source": "", "area": "", "profile": str(entry.get("profile") or ""),
                    "chat_id": str(entry.get("chat_id") or ""), "chat_title": "",
                    "item_id": entry.get("item_id") if isinstance(entry.get("item_id"), int) else None,
                    "due_at": None, "card_id": None, "from": str(entry.get("from") or ""), "next_at": next_at,
                    "can_bring_up": False, "key": key})
    out.sort(key=lambda entry: (-entry["created_at"], entry["id"]))
    return out


# ------------------------------------------------------------ never this subject

NEVER = "never_subjects"
NEVER_NEXT = "never_subjects_next_id"
MAX_NEVER = 200
MAX_KEYWORDS = 6
LABEL_LIMIT = 200
# Words that say nothing about a subject, in English and French (and dates).
_STOP = frozenset("""
about after again also always another anything around back because been before being below between both bring
cannot could does doing done down during each even every from have having here into just know last later like
made make many maybe more most much must need never next only other over please really same should since some
still such sure take than that their them then there these they thing things this those through today tomorrow
told until upon very want week what when where which while will with without would your yours you're it's
monday tuesday wednesday thursday friday saturday sunday january february march april june july august september
october november december
aussi autre autres avant avec avoir bien cela cette ceux chez comme dans demain depuis donc elle elles encore
entre est-ce faire fait faut leur leurs lors mais même meme moins notre nous parce pendant peut plus pour
pourquoi quand quel quelle quelque rappel rappeler rien sans sera sont sous suis tous tout toute toutes très
tres votre vous était etait être etre aujourd'hui hier semaine lundi mardi mercredi jeudi vendredi samedi
dimanche janvier février fevrier mars avril juin juillet août aout septembre octobre novembre décembre decembre
""".split())


def _fold(word: str) -> str:
    """A word as matched: lower case, accents off ("Réunion" is "reunion")."""
    decomposed = unicodedata.normalize("NFKD", word.casefold())
    return "".join(char for char in decomposed if not unicodedata.combining(char))


def _tokens(text: str) -> list[tuple[str, bool]]:
    """``text``'s words in order, folded, each with whether it was written
    with a capital away from the start of a sentence (a name)."""
    out = []
    start = True
    for match in re.finditer(r"[^\W\d_]+(?:['\u2019][^\W\d_]+)?|[.!?:;]", str(text or "")):
        word = match.group(0)
        if word in ".!?:;":
            start = True
            continue
        bare = re.sub(r"['\u2019]s$", "", word)
        out.append((_fold(bare), word[0].isupper() and not start))
        start = False
    return out


_STOP_FOLDED = frozenset(_fold(word) for word in _STOP)


def keywords(text: str) -> list[str]:
    """What a subject is kept as: the names in ``text`` first, then its
    longest plain words, at most MAX_KEYWORDS, none a stop word."""
    names: list[str] = []
    words: list[str] = []
    for word, named in _tokens(text):
        if len(word) < 3 or word in _STOP_FOLDED:
            continue
        if named and word not in names:
            names.append(word)
        elif not named and len(word) >= 4 and word not in words:
            words.append(word)
    words = sorted(words, key=lambda word: (-len(word), words.index(word)))
    picked = names[:3]
    picked += [word for word in words if word not in picked][:MAX_KEYWORDS - len(picked)]
    return picked


def matches(subject: dict, text: str) -> bool:
    """Whether ``text`` is about ``subject``: it has every name the subject
    keeps, and of all its keywords at least half (at least two when it keeps
    more than two; all of them when it keeps one or two)."""
    words = [str(word) for word in subject.get("keywords") or [] if isinstance(word, str) and word]
    if not words:
        return False
    have = {word for word, _ in _tokens(text)}
    names = [str(word) for word in subject.get("names") or [] if isinstance(word, str)]
    if any(name not in have for name in names):
        return False
    found = sum(1 for word in words if word in have)
    need = len(words) if len(words) <= 2 else max(2, (len(words) + 1) // 2)
    return found >= need


def subjects(pulse_store: Any) -> list[dict[str, Any]]:
    """The subjects the user dropped, newest first."""
    value = pulse_store.get(NEVER)
    rows = [row for row in value if isinstance(row, dict) and isinstance(row.get("id"), int)] if isinstance(value, list) else []
    return sorted(rows, key=lambda row: -(_number(row.get("at")) or 0.0))


def never(pulse_store: Any, *texts: Any) -> Optional[dict]:
    """The dropped subject any of ``texts`` is about, if one; never raises."""
    try:
        rows = subjects(pulse_store)
        if not rows:
            return None
        for text in texts:
            if text:
                for row in rows:
                    if matches(row, str(text)):
                        return row
    except Exception:  # noqa: BLE001 — a bad list never stops Pulse
        logger.debug("Pulse: couldn't read the dropped subjects", exc_info=True)
    return None


def add(pulse_store: Any, text: str, *, now: Optional[float] = None, card_id: Optional[int] = None) -> Optional[dict]:
    """Keeps ``text``'s subject as dropped; the entry, or None when ``text``
    has no word to keep. The same keywords twice make one entry."""
    now = time.time() if now is None else now
    words = keywords(text)
    if not words:
        return None
    names = [word for word, named in _tokens(text) if named and word in words]
    label = " ".join(str(text or "").split())[:LABEL_LIMIT]
    for _ in range(SWAP_TRIES):
        raw = pulse_store.get(NEVER)
        rows = subjects(pulse_store)
        same = next((row for row in rows if sorted(row.get("keywords") or []) == sorted(words)), None)
        if same is not None:
            return same
        counter = pulse_store.get(NEVER_NEXT)
        number = counter if isinstance(counter, int) and not isinstance(counter, bool) and counter > 0 else 1
        if not pulse_store.swap(NEVER_NEXT, counter, number + 1):
            continue
        row = {"id": number, "at": now, "keywords": words, "names": list(dict.fromkeys(names)), "label": label,
               "card_id": card_id}
        if pulse_store.swap(NEVER, raw, [row, *rows][:MAX_NEVER]):
            return row
    return None


def remove(pulse_store: Any, subject_id: int) -> bool:
    """Drops a subject from the list; whether it was there."""
    for _ in range(SWAP_TRIES):
        raw = pulse_store.get(NEVER)
        rows = subjects(pulse_store)
        kept = [row for row in rows if row["id"] != subject_id]
        if len(kept) == len(rows):
            return False
        if pulse_store.swap(NEVER, raw, kept):
            return True
    return False


def entry(row: dict) -> dict[str, Any]:
    """A subject as the apps read it."""
    return {"id": row["id"], "label": str(row.get("label") or ""), "keywords": list(row.get("keywords") or []),
            "created_at": _number(row.get("at")) or 0.0}


def card_text(card: dict) -> str:
    """What a card is about, for its subject: its title, else its news."""
    title = str(card.get("title") or "").strip()
    news = str(card.get("news") or "").strip()
    return title if title and len(keywords(title)) >= 2 else news or title

