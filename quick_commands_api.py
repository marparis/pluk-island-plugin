"""The quick commands' Dashboard routes (quick_commands.py), mounted with the plugin's others at
/api/plugins/pluk_notify/, behind the Dashboard's own sign-in like every plugin route.

    GET    /quick-commands            {ok, commands: [{id, phrase, kind, target}], kinds}
    POST   /quick-commands            {phrase, kind, target}: adds one (made in the app, never by an agent)
    POST   /quick-commands/{id}       {phrase?, kind?, target?}: changes one
    DELETE /quick-commands/{id}       removes one
    POST   /quick-commands/{id}/run   runs one now, at most a few seconds: {ok, line, status?, error?, ms}

The phone's settings page and the watch (through the phone) are the only callers.
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
from typing import Any, Dict

from fastapi import APIRouter, HTTPException, Request, Response

from . import quick_commands

router = APIRouter()

MAX_BODY = 4 * 1024
NO_STORE = {"Cache-Control": "no-store"}
# A tap is a run: generous for a person, tight for a loop gone wrong.
LIMITS = {"read": (120, 60.0), "write": (40, 60.0), "run": (30, 60.0)}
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


async def _body(request: Request) -> Dict[str, Any]:
    raw = await request.body()
    if len(raw) > MAX_BODY:
        raise HTTPException(status_code=413, detail="Body too large", headers=NO_STORE)
    try:
        value = json.loads(raw.decode("utf-8")) if raw else {}
    except (ValueError, UnicodeDecodeError):
        raise HTTPException(status_code=400, detail="Body is not JSON", headers=NO_STORE) from None
    if not isinstance(value, dict):
        raise HTTPException(status_code=400, detail="Body is not a JSON object", headers=NO_STORE)
    return value


def _error(error: quick_commands.CommandError) -> HTTPException:
    return HTTPException(status_code=error.status, detail=str(error), headers=NO_STORE)


@router.get("/quick-commands")
async def list_commands(response: Response) -> Dict[str, Any]:
    response.headers.update(NO_STORE)
    _limited("read")
    return {"ok": True, "commands": await asyncio.to_thread(quick_commands.items), "kinds": list(quick_commands.KINDS)}


@router.post("/quick-commands")
async def add_command(request: Request, response: Response) -> Dict[str, Any]:
    response.headers.update(NO_STORE)
    _limited("write")
    body = await _body(request)
    try:
        command = await asyncio.to_thread(lambda: quick_commands.add(body.get("phrase"), body.get("kind"), body.get("target")))
    except quick_commands.CommandError as error:
        raise _error(error) from None
    return {"ok": True, "command": command}


@router.post("/quick-commands/{ident}")
async def change_command(ident: str, request: Request, response: Response) -> Dict[str, Any]:
    response.headers.update(NO_STORE)
    _limited("write")
    body = await _body(request)
    if not any(k in body for k in ("phrase", "kind", "target")):
        raise HTTPException(status_code=400, detail="nothing to change", headers=NO_STORE)
    try:
        command = await asyncio.to_thread(lambda: quick_commands.change(
            ident, phrase=body.get("phrase"), kind=body.get("kind"), target=body.get("target")))
    except quick_commands.CommandError as error:
        raise _error(error) from None
    return {"ok": True, "command": command}


@router.delete("/quick-commands/{ident}")
async def remove_command(ident: str, response: Response) -> Dict[str, Any]:
    response.headers.update(NO_STORE)
    _limited("write")
    if not await asyncio.to_thread(lambda: quick_commands.remove(ident)):
        raise HTTPException(status_code=404, detail="no such command", headers=NO_STORE)
    return {"ok": True}


@router.post("/quick-commands/{ident}/run")
async def run_command(ident: str, response: Response) -> Dict[str, Any]:
    response.headers.update(NO_STORE)
    _limited("run")
    try:
        result = await asyncio.to_thread(lambda: quick_commands.run(ident))
    except quick_commands.CommandError as error:
        raise _error(error) from None
    return result
