"""pluk_show cards' Dashboard routes, under /api/plugins/pluk_notify, behind the Dashboard's own sign-in like every
plugin route (after Hermes Conduit's dashboard/api/boards.py; MIT, (c) 2026 Hermes Conduit contributors).

    GET  /boards/card-state?profile=&session=..   {ok, states: {key: [{name, number|text|on|numbers|texts}]}}: the
                                                  chat's interactive cards as the user left them (session: the chat's
                                                  ids, up to 4, repeated)
    POST /boards/card-state?profile=              {sessions: [ids], key, title?, state: [...]}: a card's state once
                                                  the user stops changing it; answers {ok, states}. Refused (400)
                                                  unless pluk_show drew an interactive card of that key in the chat
                                                  and every value is one the card declared, of its type (card_state)
    POST /boards/export?profile=                  {card}: the card as drawn, with what the user set on it ->
                                                  {ok, title, markdown, tables: [{title, csv}]} (card_export); the
                                                  picture is drawn by the app
    GET  /boards/runtime.js                       the card runtime the apps run an interactive card's code with
                                                  (pulse/cards/card-runtime.js, Conduit's runtime.js), to fetch or
                                                  bundle; ``X-Card-Schema`` names the schema version it goes with

A refusal is a 4xx with ``detail``.
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from fastapi import APIRouter, HTTPException, Query, Request, Response

router = APIRouter()

NO_STORE = {"Cache-Control": "no-store"}
# The largest state a card holds (24 lists of 100 texts of 200 characters) with its JSON, and the chat's ids.
STATE_MAX_BODY = 512 * 1024
# A card full of tables.
EXPORT_MAX_BODY = 1024 * 1024
LIMITS = {"state": (240, 60.0), "export": (60, 60.0)}
RUNTIME = Path(__file__).resolve().parent / "pulse" / "cards" / "card-runtime.js"
_hits: dict[str, list[float]] = {}
_hits_lock = threading.Lock()


def _limited(bucket: str) -> None:
    limit, window = LIMITS[bucket]
    now = time.monotonic()
    with _hits_lock:
        recent = [t for t in _hits.get(bucket, []) if now - t < window]
        if len(recent) >= limit:
            raise HTTPException(status_code=429, detail="Too many card requests; try again shortly", headers=NO_STORE)
        recent.append(now)
        _hits[bucket] = recent


async def _body(request: Request, cap: int) -> Dict[str, Any]:
    raw = await request.body()
    if len(raw) > cap:
        raise HTTPException(status_code=413, detail="Body too large", headers=NO_STORE)
    try:
        value = json.loads(raw.decode("utf-8")) if raw else {}
    except (ValueError, UnicodeDecodeError):
        raise HTTPException(status_code=400, detail="Body is not JSON", headers=NO_STORE) from None
    if not isinstance(value, dict):
        raise HTTPException(status_code=400, detail="Expected a JSON object", headers=NO_STORE)
    return value


def _home(profile: Optional[str]) -> Any:
    from . import work_api

    return work_api._profile_home(work_api._profile(profile))


async def _run(bucket: str, action: Callable[[], Dict[str, Any]]) -> Dict[str, Any]:
    from . import card_state

    _limited(bucket)
    try:
        answer = await asyncio.to_thread(action)
    except card_state.CardStateError as exc:
        raise HTTPException(status_code=400, detail=str(exc), headers=NO_STORE) from None
    except OSError:
        raise HTTPException(status_code=503, detail="Cards can't be read or saved right now", headers=NO_STORE) from None
    return {"ok": True, **answer}


@router.get("/boards/card-state")
async def get_card_state(response: Response, profile: Optional[str] = None,
                         session: List[str] = Query(default=[])) -> Any:
    from . import card_state

    response.headers["Cache-Control"] = "no-store"
    home = _home(profile)
    return await _run("state", lambda: {"states": card_state.CardStateStore(home).states(session)})


@router.post("/boards/card-state")
async def post_card_state(request: Request, response: Response, profile: Optional[str] = None) -> Any:
    from . import card_state

    response.headers["Cache-Control"] = "no-store"
    home = _home(profile)
    body = await _body(request, STATE_MAX_BODY)
    return await _run("state", lambda: {"states": card_state.CardStateStore(home).save(body)})


def _export(body: Dict[str, Any]) -> Dict[str, Any]:
    from . import card_export

    exported = card_export.export(body.get("card"))
    if exported is None:
        raise HTTPException(status_code=400, detail="Expected a JSON object with a card the apps draw",
                            headers=NO_STORE)
    return exported


@router.post("/boards/export")
async def post_card_export(request: Request, response: Response, profile: Optional[str] = None) -> Any:
    response.headers["Cache-Control"] = "no-store"
    _home(profile)  # an unknown profile is refused like everywhere else
    body = await _body(request, EXPORT_MAX_BODY)
    return await _run("export", lambda: _export(body))


@router.get("/boards/runtime.js")
async def get_card_runtime() -> Any:
    from .pulse import card_schema

    try:
        text = await asyncio.to_thread(RUNTIME.read_text, encoding="utf-8")
    except OSError:
        raise HTTPException(status_code=404, detail="This plugin install has no card runtime", headers=NO_STORE) from None
    return Response(content=text, media_type="application/javascript; charset=utf-8",
                    headers={"Cache-Control": "private, max-age=3600", "X-Card-Schema": str(card_schema.VERSION),
                             "X-Content-Type-Options": "nosniff"})
