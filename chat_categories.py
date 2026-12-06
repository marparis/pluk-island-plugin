"""Chat categories: folders the user makes for their chats (Home, Work…), across every bot of this Hermes, the same on the
phone and in the Cockpit.

After Hermes Conduit's chat categories (MIT, (c) 2026 kaishi00 and the Hermes Conduit contributors; see LICENSE-CONDUIT),
written again for PLUK. Conduit syncs them as ``chats.categories``; here they live in one small file under the plugin's
folder (``chat-categories.json``), read and written whole by the apps through ``GET``/``POST /chat-categories``.

The rules (Conduit's):
- a chat is in one category at a time, filed by ``<profile>/<session id>``;
- a category is its name, in any case; it exists while a chat is in it: there are no empty categories;
- the order of the headings is kept (``order``); a name not in it comes last, A to Z;
- deleting a category sends its chats back to the day sections and changes nothing else.

A write carries the version it was read at; a stale one is refused (409) so two devices never overwrite each other.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from pathlib import Path
from typing import Any, Dict, List

FILE = "chat-categories.json"
MAX_CHATS = 5000
MAX_NAME = 40
MAX_KEY = 300
_KEY = re.compile(r"^[A-Za-z0-9_.-]{1,64}/[^\s/]{1,200}$")


class CategoryError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


def clean_name(value: Any) -> str:
    """A category's name as shown: one line, trimmed, at most MAX_NAME characters; "" when there is none."""
    if not isinstance(value, str):
        return ""
    return " ".join(value.split())[:MAX_NAME]


def _empty() -> Dict[str, Any]:
    return {"version": 0, "filing": {}, "order": []}


def normal(data: Any) -> Dict[str, Any]:
    """The stored value, tidy: valid keys and names only, names deduplicated in any case, the order of names in use."""
    if not isinstance(data, dict):
        return _empty()
    filing: Dict[str, str] = {}
    spelled: Dict[str, str] = {}  # lower-case name -> the first spelling seen
    raw = data.get("filing") if isinstance(data.get("filing"), dict) else {}
    for key, name in list(raw.items())[:MAX_CHATS]:
        name = clean_name(name)
        if not name or not isinstance(key, str) or len(key) > MAX_KEY or not _KEY.match(key):
            continue
        filing[key] = spelled.setdefault(name.lower(), name)
    used = {n.lower(): n for n in filing.values()}
    order: List[str] = []
    for name in data.get("order") or []:
        found = used.get(clean_name(name).lower())
        if found and found not in order:
            order.append(found)
    order += sorted((n for n in used.values() if n not in order), key=str.lower)
    version = data.get("version")
    return {"version": version if isinstance(version, int) and version >= 0 else 0, "filing": filing, "order": order}


def read(folder: Path) -> Dict[str, Any]:
    try:
        return normal(json.loads((Path(folder) / FILE).read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return _empty()


def write(folder: Path, body: Any) -> Dict[str, Any]:
    """{version, filing, order}: the whole new value, at the version it was read at. Returns what is stored now."""
    if not isinstance(body, dict) or not isinstance(body.get("filing"), dict):
        raise CategoryError(400, "Expected {version, filing, order}")
    if len(body["filing"]) > MAX_CHATS:
        raise CategoryError(413, "Too many chats filed")
    folder = Path(folder)
    current = read(folder)
    if body.get("version") != current["version"]:
        raise CategoryError(409, "The categories changed on another device; read them again")
    value = normal({**body, "version": current["version"] + 1})
    folder.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=str(folder), prefix=FILE + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(value, handle, separators=(",", ":"), ensure_ascii=False)
        os.replace(temporary, folder / FILE)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise
    return value
