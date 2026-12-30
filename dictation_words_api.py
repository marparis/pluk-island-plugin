"""The dictation word list's Dashboard routes (dictation_words.py), mounted with the plugin's others at
/api/plugins/pluk_notify/, behind the Dashboard's own sign-in like every plugin route.

    GET    /dictation-words        {ok, words: [{id, word, heard: [...]}]}
    POST   /dictation-words        {word, heard?: [...]}: adds a word, or gives the same word its new spellings
    DELETE /dictation-words/{id}   removes one

The apps' Voice settings are the only callers.
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
from typing import Any, Dict

from fastapi import APIRouter, HTTPException, Request, Response

from . import dictation_words

router = APIRouter()

MAX_BODY = 4 * 1024
NO_STORE = {"Cache-Control": "no-store"}
LIMITS = {"read": (120, 60.0), "write": (60, 60.0)}
_hits: dict[str, list[float]] = {}
_hits_lock = threading.Lock()


def _limited(bucket: str) -> None:
    limit, window = LIMITS[bucket]
    now = time.monotonic()
    with _hits_lock:
        recent = [t for t in _hits.get(bucket, []) if now - t < window]
        if len(recent) >= limit:
            raise HTTPException(status_code=429, detail="Too many requests; try again shortly", headers=NO_STORE)
        recent.append(now)
        _hits[bucket] = recent


@router.get("/dictation-words")
async def list_words(response: Response) -> Dict[str, Any]:
    response.headers.update(NO_STORE)
    _limited("read")
    return {"ok": True, "words": await asyncio.to_thread(dictation_words.items)}


@router.post("/dictation-words")
async def add_word(request: Request, response: Response) -> Dict[str, Any]:
    response.headers.update(NO_STORE)
    _limited("write")
    raw = await request.body()
    if len(raw) > MAX_BODY:
        raise HTTPException(status_code=413, detail="Body too large", headers=NO_STORE)
    try:
        body = json.loads(raw.decode("utf-8")) if raw else {}
    except (ValueError, UnicodeDecodeError):
        raise HTTPException(status_code=400, detail="Body is not JSON", headers=NO_STORE) from None
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="Body is not a JSON object", headers=NO_STORE)
    try:
        entry = await asyncio.to_thread(lambda: dictation_words.add(body.get("word"), body.get("heard")))
    except dictation_words.WordError as error:
        raise HTTPException(status_code=error.status, detail=str(error), headers=NO_STORE) from None
    return {"ok": True, "word": entry}


@router.delete("/dictation-words/{ident}")
async def remove_word(ident: str, response: Response) -> Dict[str, Any]:
    response.headers.update(NO_STORE)
    _limited("write")
    if not await asyncio.to_thread(lambda: dictation_words.remove(ident)):
        raise HTTPException(status_code=404, detail="no such word", headers=NO_STORE)
    return {"ok": True}
