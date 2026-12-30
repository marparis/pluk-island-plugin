"""Reply threads on the Dashboard (reply_threads.py), mounted with the plugin's others at /api/plugins/pluk_notify/,
behind the Dashboard's own sign-in like every plugin route.

    GET  /reply-threads?key=<profile>/<session id>   {ok, version, threads}
    POST /reply-threads  {key, version, threads}     the conversation's whole new value; 409 when the version is stale

Only the apps call these, while a conversation shows. Nothing here reads or changes a conversation of Hermes.
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
from typing import Any, Dict

from fastapi import APIRouter, HTTPException, Request, Response

from . import reply_threads
from .store import Store

router = APIRouter()

NO_STORE = {"Cache-Control": "no-store"}
LIMITS = {"read": (240, 60.0), "write": (60, 60.0)}
MAX_BODY = 256 * 1024
_hits: dict[str, list[float]] = {}
_hits_lock = threading.Lock()
_write_lock = threading.Lock()


def _limited(bucket: str) -> None:
    limit, window = LIMITS[bucket]
    now = time.monotonic()
    with _hits_lock:
        recent = [t for t in _hits.get(bucket, []) if now - t < window]
        if len(recent) >= limit:
            raise HTTPException(status_code=429, detail="Too many requests; try again shortly", headers=NO_STORE)
        recent.append(now)
        _hits[bucket] = recent


@router.get("/reply-threads")
async def get_threads(response: Response, key: str = "") -> Dict[str, Any]:
    response.headers.update(NO_STORE)
    _limited("read")
    try:
        return {"ok": True, **await asyncio.to_thread(lambda: reply_threads.read(Store().folder, key))}
    except reply_threads.ThreadError as error:
        raise HTTPException(status_code=error.status, detail=str(error), headers=NO_STORE) from None


@router.post("/reply-threads")
async def post_threads(request: Request, response: Response) -> Dict[str, Any]:
    response.headers.update(NO_STORE)
    _limited("write")
    raw = await request.body()
    if len(raw) > MAX_BODY:
        raise HTTPException(status_code=413, detail="Too large", headers=NO_STORE)
    try:
        body = json.loads(raw)
    except ValueError:
        raise HTTPException(status_code=400, detail="Expected JSON", headers=NO_STORE) from None

    def save() -> Dict[str, Any]:
        with _write_lock:
            return reply_threads.write(Store().folder, body)

    try:
        return {"ok": True, **await asyncio.to_thread(save)}
    except reply_threads.ThreadError as error:
        raise HTTPException(status_code=error.status, detail=str(error), headers=NO_STORE) from None
