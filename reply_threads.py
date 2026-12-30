"""Reply threads: a follow-up to one message of a bot, shown apart with its answer, the same on every device.

After Kyllene's synced reply threads (Giton22/kyllene #678, MIT, (c) 2026 Giton22 and the Kyllene contributors), written
again for PLUK. A thread changes only what the apps show: the bot keeps its one conversation and Hermes sees the same
messages. Kyllene keeps the links in the profile's metadata; here they live in one small file under the plugin's folder
(``reply-threads.json``), read and written one conversation at a time through ``GET``/``POST /reply-threads``.

What is kept, per conversation (``<profile>/<session id>``):
- ``threads``: ``[{root, turns: [{id, sent, digest}]}]``. ``root``: the row id of the message answered. A turn is one of
  the user's messages sent in that thread: its row id once Hermes stored it (``id``), and until then when it was sent
  (``sent``, Unix seconds) and a short hash of its words (``digest``), so any device can find it again. The bot's answer
  to a turn is whatever follows that row, so it is never listed. No words of a message are kept here.
- ``version``: a write carries the version it was read at; a stale one is refused (409), so two devices never overwrite
  each other.

A link whose message is gone is simply ignored by the apps: the messages then show in the conversation as they always did.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List

FILE = "reply-threads.json"
MAX_CHATS = 500
MAX_THREADS = 200
MAX_TURNS = 200
_KEY = re.compile(r"^[A-Za-z0-9_.-]{1,64}/[^\s/]{1,200}$")
_ID = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")
_DIGEST = re.compile(r"^[0-9a-f]{12}$")


class ThreadError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


def valid_key(key: Any) -> bool:
    return isinstance(key, str) and bool(_KEY.match(key))


def _turn(value: Any) -> Dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    ident = value.get("id") if isinstance(value.get("id"), str) and _ID.match(value["id"]) else ""
    sent = value.get("sent")
    sent = int(sent) if isinstance(sent, (int, float)) and not isinstance(sent, bool) and 0 < sent < 1e11 else 0
    digest = value.get("digest") if isinstance(value.get("digest"), str) and _DIGEST.match(value["digest"]) else ""
    # found by its row, or else by when it was sent and what it said
    if not ident and not (sent and digest):
        return None
    return {"id": ident, "sent": sent, "digest": digest}


def threads(value: Any) -> List[Dict[str, Any]]:
    """A conversation's threads, tidy: one per root, a turn in one thread only, nothing past the bounds."""
    out: List[Dict[str, Any]] = []
    roots: Dict[str, Dict[str, Any]] = {}
    seen: set = set()
    for item in value if isinstance(value, list) else []:
        root = item.get("root") if isinstance(item, dict) else None
        if not isinstance(root, str) or not _ID.match(root):
            continue
        thread = roots.get(root)
        if thread is None:
            if len(out) >= MAX_THREADS:
                continue
            thread = {"root": root, "turns": []}
            roots[root] = thread
            out.append(thread)
        for raw in item.get("turns") if isinstance(item.get("turns"), list) else []:
            turn = _turn(raw)
            if turn is None or len(thread["turns"]) >= MAX_TURNS:
                continue
            mark = turn["id"] or (turn["sent"], turn["digest"])
            if mark in seen:
                continue
            seen.add(mark)
            thread["turns"].append(turn)
    # a thread is its turns: one that has none is no thread; a message sent in a thread starts none of its own
    placed = {t["id"] for thread in out for t in thread["turns"] if t["id"]}
    return [thread for thread in out if thread["turns"] and thread["root"] not in placed]


def _load(folder: Path) -> Dict[str, Any]:
    try:
        data = json.loads((Path(folder) / FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    chats = data.get("chats") if isinstance(data, dict) else None
    out: Dict[str, Any] = {}
    for key, chat in (chats.items() if isinstance(chats, dict) else []):
        if not valid_key(key) or not isinstance(chat, dict):
            continue
        version = chat.get("version")
        at = chat.get("at")
        out[key] = {
            "version": version if isinstance(version, int) and not isinstance(version, bool) and version >= 0 else 0,
            "at": at if isinstance(at, (int, float)) and not isinstance(at, bool) else 0,
            "threads": threads(chat.get("threads")),
        }
    return out


def read(folder: Path, key: str) -> Dict[str, Any]:
    """{version, threads} of one conversation; version 0 and no thread when nothing was ever kept for it."""
    if not valid_key(key):
        raise ThreadError(400, "Not a conversation")
    chat = _load(folder).get(key)
    return {"version": chat["version"], "threads": chat["threads"]} if chat else {"version": 0, "threads": []}


def write(folder: Path, body: Any, now: float | None = None) -> Dict[str, Any]:
    """{key, version, threads}: one conversation's whole new value, at the version it was read at. Returns what is kept."""
    if not isinstance(body, dict) or not valid_key(body.get("key")) or not isinstance(body.get("threads"), list):
        raise ThreadError(400, "Expected {key, version, threads}")
    if len(body["threads"]) > MAX_THREADS:
        raise ThreadError(413, "Too many threads")
    folder = Path(folder)
    chats = _load(folder)
    key = body["key"]
    current = chats.get(key, {"version": 0})
    if body.get("version") != current["version"] or isinstance(body.get("version"), bool):
        raise ThreadError(409, "The threads changed on another device; read them again")
    kept = threads(body["threads"])
    # the version only grows, so a device that read before a conversation's threads were all removed is still refused
    chats[key] = {"version": current["version"] + 1, "at": time.time() if now is None else now, "threads": kept}
    if len(chats) > MAX_CHATS:
        # the conversations written longest ago go first
        for old in sorted(chats, key=lambda k: chats[k]["at"])[: len(chats) - MAX_CHATS]:
            if old != key:
                del chats[old]
    folder.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=str(folder), prefix=FILE + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump({"chats": chats}, handle, separators=(",", ":"), ensure_ascii=False)
        os.replace(temporary, folder / FILE)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise
    return {"version": chats[key]["version"], "threads": kept}
