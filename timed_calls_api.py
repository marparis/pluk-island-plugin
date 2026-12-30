"""The calls set for later, on the Dashboard (timed_calls.py), mounted with the plugin's others at
/api/plugins/pluk_notify/, behind the Dashboard's own sign-in like every plugin route.

    GET    /timed-calls        {ok, calls: [{id, profile, session_id, title, reason, due}]}
    DELETE /timed-calls/{id}   removes one: it will not ring

The apps' Notifications settings are the only callers. An agent sets a call with its pluk_call_user tool, never here.
"""

from __future__ import annotations

import asyncio
import threading
import time
from typing import Any, Dict

from fastapi import APIRouter, HTTPException, Response

from . import timed_calls
from .store import Store

router = APIRouter()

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


@router.get("/timed-calls")
async def list_calls(response: Response) -> Dict[str, Any]:
    response.headers.update(NO_STORE)
    _limited("read")
    return {"ok": True, "calls": await asyncio.to_thread(lambda: timed_calls.waiting(Store().folder, time.time()))}


@router.delete("/timed-calls/{ident}")
async def remove_call(ident: str, response: Response) -> Dict[str, Any]:
    response.headers.update(NO_STORE)
    _limited("write")
    if not await asyncio.to_thread(lambda: timed_calls.remove(Store().folder, ident)):
        raise HTTPException(status_code=404, detail="no such call", headers=NO_STORE)
    return {"ok": True}
