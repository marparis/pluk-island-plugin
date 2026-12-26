"""The Dashboard routes that keep PLUK's devices in step, mounted with the plugin's others at /api/plugins/pluk_notify/
(after hermes-conduit-notifier 0.297.0 to 0.313.0; MIT, (c) 2026 Hermes Conduit contributors):

    POST /notifications/clear   {kind: "completion"|"waiting", profile, session_id?, request_id?, device_id?}: a chat
                                read or a wait answered on one device; the others get a quiet push that takes the
                                notification off (device_id, the sender, is not woken): {seq, sent, coalesced}
    GET  /notifications/clears  ?after=<seq>: the clears since, for the PC: {seq, clears: [...]}
    GET  /chats/sync            ?profile=: the composer drafts and starred chats: {revision, server_time, drafts, stars}
    POST /chats/sync            ?profile=, {installation_id, device?, drafts?, stars?}: merged, newest wins; the snapshot
    GET  /pluk-settings         "Let Hermes change PLUK's settings": the mode, what each app shares, the server's own,
                                what waits and what happened (pluk_settings.py)
    PUT  /pluk-settings         {installation_id, device?, mode?, settings: [...], results?: [...]}: an app's upload;
                                answers with the mode and what waits for it
    POST /pluk-settings/mode    {mode: "off"|"ask"|"small"}
    POST /pluk-settings/answer  {id, apply: bool}: the user's Apply or Dismiss on a change the server owns
    POST /pluk-settings/undo    {id}: Undo on a change the server applied

Behind the Dashboard's own sign-in, like every plugin route. Nothing here runs unless an app calls it.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import threading
import time
from typing import Any, Callable, Dict, Optional

from fastapi import APIRouter, HTTPException, Request, Response

router = APIRouter()
NO_STORE = {"Cache-Control": "no-store"}
MAX_BODY = 16 * 1024
CHAT_SYNC_MAX_BODY = 600 * 1024
_LIMITS = {"clear": (240, 60.0), "sync": (120, 60.0), "settings": (60, 60.0)}
_hits: dict[str, list[float]] = {}
_hits_lock = threading.Lock()


def _module(name: str) -> Any:
    return importlib.import_module(f"{__package__}.{name}")


def _limited(bucket: str) -> None:
    limit, window = _LIMITS[bucket]
    now = time.monotonic()
    with _hits_lock:
        recent = [t for t in _hits.get(bucket, []) if now - t < window]
        if len(recent) >= limit:
            raise HTTPException(status_code=429, detail="Too many requests; try again shortly", headers=NO_STORE)
        recent.append(now)
        _hits[bucket] = recent


async def _body(request: Request, limit: int = MAX_BODY) -> Dict[str, Any]:
    raw = await request.body()
    if len(raw) > limit:
        raise HTTPException(status_code=413, detail="Body too large", headers=NO_STORE)
    try:
        value = json.loads(raw.decode("utf-8")) if raw else {}
    except (ValueError, UnicodeDecodeError):
        raise HTTPException(status_code=400, detail="Body is not JSON", headers=NO_STORE) from None
    if not isinstance(value, dict):
        raise HTTPException(status_code=400, detail="Body is not a JSON object", headers=NO_STORE)
    return value


async def _run(bucket: str, response: Response, action: Callable[[], Dict[str, Any]],
               errors: tuple = ()) -> Dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    _limited(bucket)
    try:
        return {"ok": True, **(await asyncio.to_thread(action))}
    except errors as error:  # type: ignore[misc]
        code = getattr(error, "code", "invalid")
        status = getattr(error, "status", None) or {"too_large": 413, "too_many": 413, "unavailable": 503}.get(code, 400)
        raise HTTPException(status_code=status, detail={"code": code, "error": str(error)},
                            headers=NO_STORE) from None


# ------------------------------------------------------------ notifications cleared everywhere (C7)

@router.post("/notifications/clear")
async def post_notifications_clear(request: Request, response: Response) -> Dict[str, Any]:
    body = await _body(request)
    clear = _module("notifications_clear")
    return await _run("clear", response, lambda: clear.clear(body), (clear.ClearError,))


@router.get("/notifications/clears")
async def get_notifications_clears(response: Response, after: int = 0) -> Dict[str, Any]:
    clear = _module("notifications_clear")
    return await _run("clear", response, lambda: clear.after(after))


# ------------------------------------------------------------ drafts and starred chats (C8)

def _profile_home(profile: Optional[str]) -> Any:
    events = _module("events")
    name = profile or "default"
    if events.profile_name(name) != name:
        raise HTTPException(status_code=400, detail="`profile` names a Hermes profile", headers=NO_STORE)
    try:
        from hermes_cli.profiles import get_profile_dir

        return get_profile_dir(name)
    except Exception:  # noqa: BLE001 - an older Hermes, or tests
        root = _module("store").hermes_root()
        return root if name == "default" else root / "profiles" / name.lower()


@router.get("/chats/sync")
async def get_chats_sync(response: Response, profile: Optional[str] = None) -> Dict[str, Any]:
    sync = _module("chat_sync")
    home = _profile_home(profile)
    return await _run("sync", response, lambda: sync.ChatSyncStore(home).snapshot(), (sync.ChatSyncError,))


@router.post("/chats/sync")
async def post_chats_sync(request: Request, response: Response, profile: Optional[str] = None) -> Dict[str, Any]:
    sync = _module("chat_sync")
    home = _profile_home(profile)
    body = await _body(request, CHAT_SYNC_MAX_BODY)
    return await _run("sync", response, lambda: sync.ChatSyncStore(home).sync(body), (sync.ChatSyncError,))


# ------------------------------------------------------------ Hermes and PLUK's settings (C12)

@router.get("/pluk-settings")
async def get_pluk_settings(response: Response) -> Dict[str, Any]:
    settings = _module("pluk_settings")
    return await _run("settings", response, settings.view, (settings.SettingsError,))


@router.put("/pluk-settings")
async def put_pluk_settings(request: Request, response: Response) -> Dict[str, Any]:
    settings = _module("pluk_settings")
    body = await _body(request, 64 * 1024)
    return await _run("settings", response, lambda: settings.sync(body), (settings.SettingsError,))


@router.post("/pluk-settings/mode")
async def post_pluk_settings_mode(request: Request, response: Response) -> Dict[str, Any]:
    settings = _module("pluk_settings")
    body = await _body(request)
    return await _run("settings", response, lambda: {"mode": settings.set_mode(body.get("mode"))}, (settings.SettingsError,))


@router.post("/pluk-settings/answer")
async def post_pluk_settings_answer(request: Request, response: Response) -> Dict[str, Any]:
    settings = _module("pluk_settings")
    body = await _body(request)
    return await _run("settings", response, lambda: {"result": settings.answer(body.get("id"), body.get("apply"))},
                      (settings.SettingsError,))


@router.post("/pluk-settings/undo")
async def post_pluk_settings_undo(request: Request, response: Response) -> Dict[str, Any]:
    settings = _module("pluk_settings")
    body = await _body(request)
    return await _run("settings", response, lambda: {"result": settings.undo(body.get("id"))}, (settings.SettingsError,))
