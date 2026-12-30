"""The dictation's personal word list (docs/PLAN_VEILLE_2026-12-28.md, lot 7; the idea comes from Dictator's custom
vocabulary): the names and words a speech recognizer gets wrong, kept here once so every device of the user corrects
them the same way.

One list per host, in the plugin's folder (dictation_words.json, under the store's lock). An entry is
{id, word, heard}: `word` is how it is written; `heard` the spellings the recognizer gives instead (none: the word is
only offered to the recognizer as a hint). The apps apply the list themselves, on the device, to what was dictated:
nothing here listens, transcribes or sees a dictation.

Entries are made and removed only through the Dashboard routes the apps call (dictation_words_api.py): no agent tool
writes one.
"""

from __future__ import annotations

import re
import time
import uuid
from pathlib import Path
from typing import Any

FILE = "dictation_words.json"
KEY = "words"
MAX_WORDS = 200
MAX_WORD = 60
MAX_HEARD = 6

_ID = re.compile(r"^[0-9a-f]{12}$")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


class WordError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def _update(folder: Path | None, change):
    from .store import Store, data_dir

    return Store(Path(folder) if folder is not None else data_dir())._update(FILE, KEY, change)  # noqa: SLF001


def _clean(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    return re.sub(r"\s+", " ", _CONTROL.sub(" ", value)).strip()[:MAX_WORD].strip()


def _rows(table: dict[str, Any]) -> list[dict[str, Any]]:
    rows = [v for v in table.values() if isinstance(v, dict) and _ID.match(str(v.get("id") or "")) and _clean(v.get("word"))]
    return sorted(rows, key=lambda v: (float(v.get("created") or 0), str(v.get("id"))))


def shown(entry: dict[str, Any]) -> dict[str, Any]:
    heard = entry.get("heard") if isinstance(entry.get("heard"), list) else []
    return {"id": entry["id"], "word": _clean(entry.get("word")), "heard": [h for h in (_clean(x) for x in heard) if h][:MAX_HEARD]}


def items(folder: Path | None = None) -> list[dict[str, Any]]:
    return _update(folder, lambda table: [shown(v) for v in _rows(table)])


def add(word: Any, heard: Any = None, folder: Path | None = None, now: float | None = None) -> dict[str, Any]:
    """Adds a word, or gives the same word (any case) its new `heard` spellings."""
    clean = _clean(word)
    if not clean:
        raise WordError("`word` is the word as it is written")
    if heard is not None and not isinstance(heard, list):
        raise WordError("`heard` is a list of spellings")
    spellings: list[str] = []
    for value in heard or []:
        one = _clean(value)
        if one and one.lower() != clean.lower() and one.lower() not in [s.lower() for s in spellings]:
            spellings.append(one)
    if len(spellings) > MAX_HEARD:
        raise WordError("too many spellings for one word")
    stamp = time.time() if now is None else now

    def change(table: dict[str, Any]) -> dict[str, Any]:
        same = next((v for v in _rows(table) if _clean(v.get("word")).lower() == clean.lower()), None)
        if same is not None:
            same["word"] = clean
            same["heard"] = spellings
            return shown(same)
        if len(_rows(table)) >= MAX_WORDS:
            raise WordError("the list is full", 409)
        ident = uuid.uuid4().hex[:12]
        table[ident] = {"id": ident, "word": clean, "heard": spellings, "created": stamp}
        return shown(table[ident])

    return _update(folder, change)


def remove(ident: Any, folder: Path | None = None) -> bool:
    if not isinstance(ident, str) or not _ID.match(ident):
        return False
    return bool(_update(folder, lambda table: table.pop(ident, None) is not None))
