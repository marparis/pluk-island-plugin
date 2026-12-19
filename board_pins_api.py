"""The pinned boards' Dashboard routes (board_pins.py), mounted with the plugin's others at /api/plugins/pluk_notify/,
behind the Dashboard's own sign-in like every plugin route. Pulse is one per host: these routes take no profile.

    GET    /boards/pins               {ok, pins: [{id, title, board, request, session_id, profile, cadence, pinned_at,
                                      refreshed_at, error, refreshing}], max, cadences, pulse_on}
    POST   /boards/pins               {board_id, session_id, profile?, request?, board?}: pins a board from a chat
                                      (the same board twice is one pin; 409 "full" past board_pins.MAX_PINS)
    DELETE /boards/pins/{id}          unpins one
    POST   /boards/pins/{id}          {cadence: off|daily|weekly}
    POST   /boards/pins/{id}/refresh  refresh now (at Pulse's next tick); 409 "pulse_off" or "budget"

The phone's Brief and the Cockpit's are the only callers.
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
from typing import Any, Callable, Dict

from fastapi import APIRouter, HTTPException, Request, Response

from . import board_pins

router = APIRouter()
logger = logging.getLogger(__name__)

# A board the app sends when the chat's rows don't have it: six cards of tables and charts.
MAX_BODY = 256 * 1024
NO_STORE = {"Cache-Control": "no-store"}
LIMITS = {"read": (120, 60.0), "write": (40, 60.0)}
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


def _call(action: Callable[[Any, Any], Any]) -> Any:
    from .pulse import pulse

    home = pulse.get_hermes_home()
    return action(pulse.open_store(home), home)


async def _route(bucket: str, action: Callable[[Any, Any], Any]) -> Any:
    _limited(bucket)
    try:
        return await asyncio.to_thread(_call, action)
    except board_pins.PinError as error:
        raise HTTPException(status_code=error.status, detail={"code": error.code, "error": str(error)},
                            headers=NO_STORE) from None
    except ImportError as error:
        raise HTTPException(status_code=501, detail=f"This Hermes lacks what Pulse needs: {error}",
                            headers=NO_STORE) from None
    except HTTPException:
        raise
    except Exception as error:  # noqa: BLE001 - written to Hermes' log, its kind told to the app
        logger.exception("pluk_notify: a pinned boards call failed")
        raise HTTPException(status_code=500, detail={"code": "error", "error": type(error).__name__},
                            headers=NO_STORE) from None


@router.get("/boards/pins")
async def list_pins(response: Response) -> Dict[str, Any]:
    response.headers.update(NO_STORE)
    return {"ok": True, **await _route("read", lambda store, home: board_pins.listing(store))}


@router.post("/boards/pins")
async def add_pin(request: Request, response: Response) -> Dict[str, Any]:
    response.headers.update(NO_STORE)
    body = await _body(request)
    return {"ok": True, "pin": await _route("write", lambda store, home: board_pins.pin(store, home, body))}


@router.delete("/boards/pins/{ident}")
async def remove_pin(ident: str, response: Response) -> Dict[str, Any]:
    response.headers.update(NO_STORE)
    await _route("write", lambda store, home: board_pins.unpin(store, ident))
    return {"ok": True}


@router.post("/boards/pins/{ident}")
async def change_pin(ident: str, request: Request, response: Response) -> Dict[str, Any]:
    response.headers.update(NO_STORE)
    body = await _body(request)
    return {"ok": True, "pin": await _route(
        "write", lambda store, home: board_pins.set_cadence(store, ident, body.get("cadence")))}


@router.post("/boards/pins/{ident}/refresh")
async def refresh_pin(ident: str, response: Response) -> Dict[str, Any]:
    response.headers.update(NO_STORE)
    return {"ok": True, "pin": await _route("write", lambda store, home: board_pins.ask_refresh(store, home, ident))}
