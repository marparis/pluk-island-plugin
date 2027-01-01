"""pluk_notify's routes on the Hermes Dashboard, mounted at /api/plugins/pluk_notify/.

They sit behind the Dashboard's own sign-in, like every plugin route: only
the app that signed in (the same session it reads sessions with) reaches
them. Nothing new listens on the network.

    GET  /status    what is set up (no secret)
    GET  /config    the public Firebase settings the app starts Firebase with
    POST /pair      a device gives its Firebase token and gets its id and, once, its secret
    POST /unpair    a device leaves
    GET  /waiting   what waits for the user, on every profile
    POST /test      a test notification to one device
    GET  /settings  what the user chose on the server's side (calls on or off)
    POST /settings  changes it
    POST /voice/token  a single-use Gemini Live token for the voice companion (the Google key stays on this host)
    GET  /voice/modes  the ways this host can call an agent (Classic, Gemini Live, Qwen Live), each available or not
                       with a reason code; never a key (voice_modes.py)
    POST /voice/qwen-token  a temporary Alibaba Cloud key for one Qwen Live call (the DashScope key stays on this host)
    POST /voice/gpt-session the app's WebRTC offer for one GPT-Live call, started here on the ChatGPT sign-in or the
                            OpenAI key the config allows (gpt_live.py); OpenAI's answer back, never a credential
    WS   /voice/grok-socket one Grok Live call, relayed to xAI with this host's SuperGrok sign-in or XAI_API_KEY added
                            on the way (grok_live.py); behind the Dashboard's WebSocket sign-in, never a credential back
    WS   /voice/local-socket one Local Live call, relayed to the user's own speech server (local_live.py); its turns
                            come back on it as pluk.turn, the app streams the agent's reply as pluk.turn.delta
    GET  /voice/local/v1/models, POST /voice/local/v1/chat/completions  the speech server's "model address": only with
                            the speech server's key (the Dashboard's token routes), each turn answered by the agent
    POST /update    the app brings a newer version of this plugin (every release of the app carries one); it is
                    checked, written, and each Hermes service restarts itself when it is idle (updater.py)
    GET  /artifacts what a profile's chats produced: files sent or written, pages, attachments, links
    POST /predict   suggested replies: what the user will most likely send next in a chat
    POST /side-question  a question about a chat (a run's steps summed up), answered only to the app
    GET  /calls     the calls Hermes made after `after` (seconds), for the PC to ring them too
    POST /pair-desktop        the phone leaves the PC's one-time sign-in code (pairing.py)
    GET  /pair-desktop/claim  the PC takes it with its pairing secret as bearer token
    GET  /mutes     the muted chats
    POST /mute      mutes a chat for a while or until unmuted, or unmutes it
    /pulse...       Pulse, the assistant that speaks first (pulse_api.py lists its routes)
    /workstreams... a bot's work: its workstreams, their settings and the user's actions on them (work_api.py)
    /quick-commands... the watch's quick commands, made in the app, run without a model (quick_commands_api.py)
    /dictation-words... the dictation's personal word list, shared between the devices (dictation_words_api.py)
    /timed-calls... the calls an agent set for later: listed, and removed (timed_calls_api.py)
    /reply-threads  a conversation's reply threads, the same on every device (reply_threads_api.py)
    /boards/pins... the boards pinned in the Brief, kept up to date by Pulse (board_pins_api.py)
    /notifications/clear(s), /chats/sync, /pluk-settings...  devices kept in step (devices_sync_api.py lists them)
    /boards/card-state, /boards/export, /boards/runtime.js  pluk_show's interactive cards (cards_api.py)
    GET  /memory    a profile's memory, entry by entry (MEMORY.md: what the agent learned; USER.md: what it knows of the user)
    POST /memory    adds, corrects or forgets one entry, through Hermes' own memory store (memory_files.py)
    GET  /received  what the scheduled jobs sent to the Inbox, on every profile (received.py): ?limit=; the shape of
                    Hermes' `inbox.list`, each item with its profile
    POST /received/read  {session_id, read?: true}: one run read or unread; the shape of Hermes' `inbox.read`
    POST /received/remove  {session_id}: one run out of the list (it stays out of the apps' Sessions list)
    POST /pc-work   a PC's Cockpit is there and takes the work left for its agent: {device, pc, name, from} (pc_work.py)
    POST /pc-work/result  {device, id, text, failed}: what that agent answers, given to the one who asked
    GET  /todos     the user's task list (todos.py), open items first
    POST /todos     adds one: {text, due?: "YYYY-MM-DD[ HH:MM]", zone?}; an item with a time is reminded by push
    POST /todos/{id}  ticks, unticks, renames or moves one: {done?, text?, due?, zone?}
    DELETE /todos/{id}  removes one
    GET  /forms     the agents' question forms (question_forms.py): ?session_id= for one conversation, ?status=
    POST /forms/{id}/answer  the user's answer {answer_id, selected_options?, free_text?}; the same answer_id again is
                    the same answer (idempotent), another answer to an answered form is refused (409), a closed form 410
    POST /forms/{id}/opened  the form was shown on a phone (its history says so; nothing else changes)
    POST /turn-note  {digest, note}: a note from turn_notes.NOTES for the next message with that text, given to its
                     turn by pre_llm_call and never stored in it; or {session_id, note} for every turn of a session
                     (an incognito chat); {applied: false} when this Hermes has no such hook
    GET  /calendar  the user's Google Calendar between `start` and `end`, through Hermes' google-workspace skill
                    (calendar_today.py): title, times and place only; connected: false when the skill is not set up
    GET  /reply-speed  how fast a chat's newest replies were written (tokens per second), reply_speed.py
    GET  /phone/rights        ?device_id=: what this phone gave each agent (phone_access.py)
    POST /phone/rights        {device_id, profile, rights}: the whole list this phone gives this agent now; what
                              waited for a right taken back is cancelled
    POST /phone/pending       {device_id, can?}: the requests this phone may do now, handed to it (woken by phone.ask)
    POST /phone/results/{id}  {device_id, outcome, result? | sealed?, error?}: the phone's answer, once; [sealed] is
                              the result sealed for this plugin (sealing.seal_result), opened only when the agent reads it
    POST /rotate    {device_id, have: [kids], confirm?, proof?, t?}: the phone speaks version 2 of the seal; the next key
                    is offered sealed with the current one when it is due (store.Store.rotate)
    POST /matrix/notify  the user's Matrix server says a message should ring a phone (through the proxy, with this
                    plugin's gateway key as bearer token, the only credential the route takes): the phone named gets
                    the message's ids, sealed (matrix_push.py); never its text
    GET  /matrix/push    whether this host can be the Matrix push gateway, and the path the app registers
    GET  /matrix/agent   the agent that reads the allowed conversations: linked or not, which agent, the depth, the
                         Brief summary, the allowed list (matrix_agent.py); never the session's token
    POST /matrix/agent/link, /unlink, /settings, /allow, /revoke   linking it (a single-use login token or the password,
                         used once), choosing, allowing one conversation, taking everything back
    GET  /matrix/agent/drafts, POST /matrix/agent/drafts/done   its drafts, and one sent or refused
    GET  /matrix/agent/log, POST /matrix/agent/log/clear         what it read (never the messages)
    GET  /matrix/agent/brief  the day's count per allowed conversation, for the Brief (no model)
    POST /answer    deny one waiting approval (the "Deny" button of a notification), or allow it once ("Approve",
                    after Conduit 0.216): only with the whole command the notification showed, the same as the one
                    waiting, and only a short one; the phone asks for its unlock (fingerprint or code) before sending.

Hermes loads this file by path, outside any package, so the plugin's own
modules (one folder up) are loaded here as a private package (the way
hermes-conduit-notifier's dashboard/plugin_api.py loads its own; MIT,
(c) 2026 Hermes Conduit contributors).
"""

from __future__ import annotations

import asyncio
import importlib
import json
import os
import re
import sys
import threading
import time
import types
from typing import Any, Dict, Optional

from fastapi import APIRouter, HTTPException, Query, Request, Response, WebSocket

_PACKAGE = "_pluk_notify_lib"


def _library() -> Any:
    package = sys.modules.get(_PACKAGE)
    if package is None:
        package = types.ModuleType(_PACKAGE)
        package.__path__ = [os.path.dirname(os.path.dirname(os.path.abspath(__file__)))]  # type: ignore[attr-defined]
        sys.modules[_PACKAGE] = package
    return types.SimpleNamespace(**{name: importlib.import_module(f"{_PACKAGE}.{name}")
                                    for name in ("store", "received", "delivery", "sealing", "events", "cli", "gemini", "updater",
                                                 "artifacts_index", "predict", "side", "pulse_api", "work_api", "pairing", "memory_files", "reply_speed", "voice_modes", "gpt_live", "grok_live", "local_live", "in_use", "cron_bot_chat", "context_baseline", "chat_categories", "chat_tasks", "todos", "calendar_today", "turn_notes", "keep_in_mind", "goals", "watches", "signin_key", "question_forms", "reply_grace", "phone_access", "quick_commands_api", "dictation_words_api", "timed_calls_api", "reply_threads_api", "board_pins_api", "cards_api", "pc_work", "matrix_push", "matrix_agent", "devices_sync_api")})


lib = _library()
router = APIRouter()
# Pulse's routes (pulse_api.py, after Hermes Conduit's; MIT, (c) 2026 Hermes Conduit contributors)
router.include_router(lib.pulse_api.router)
# Bot workstreams' routes (work_api.py, after Hermes Conduit's; MIT, (c) 2026 Hermes Conduit contributors)
router.include_router(lib.work_api.router)
# The watch's quick commands (quick_commands_api.py; docs/PLAN_VEILLE_2026-12-19.md lot 6)
router.include_router(lib.quick_commands_api.router)
# The dictation's personal word list, shared between the devices (dictation_words_api.py; docs/PLAN_VEILLE_2026-12-28.md lot 7)
router.include_router(lib.dictation_words_api.router)
# The calls an agent set for later, listed and removed (timed_calls_api.py; docs/PLAN_VEILLE_2026-12-28.md lot 6)
router.include_router(lib.timed_calls_api.router)
# A conversation's reply threads (reply_threads_api.py; docs/PLAN_VEILLE_2026-12-28.md lot 10a)
router.include_router(lib.reply_threads_api.router)
# The boards pinned in the Brief, refreshed by Pulse (board_pins_api.py; docs/PLAN_VEILLE_2026-12-19.md lot 5c)
router.include_router(lib.board_pins_api.router)
# Devices kept in step: notifications cleared everywhere, drafts and starred chats, Hermes and PLUK's settings
# (devices_sync_api.py, after Hermes Conduit's; MIT, (c) 2026 Hermes Conduit contributors)
router.include_router(lib.devices_sync_api.router)
# pluk_show cards: interactive cards' state, export as text and CSV, the card runtime (cards_api.py; Conduit 0.308, 0.339)
router.include_router(lib.cards_api.router)
# Pairing the PC with the phone (pairing.py): the claim route accepts the pairing secret, and only that
PAIRING_READY = lib.pairing.register()
MATRIX_PUSH_READY = lib.matrix_push.register(lib.store.data_dir())

MAX_BODY = 16 * 1024
# The whole plugin, as base64 in JSON.
MAX_UPDATE_BODY = 6 * 1024 * 1024
try:
    lib.updater.start_watch()  # the Dashboard's own service restarts itself too, when no turn runs in it
except Exception:  # noqa: BLE001
    pass
try:
    lib.reply_grace.start()  # answers keep going when the app leaves the screen (reply_grace.py)
except Exception:  # noqa: BLE001
    pass
# Generous for an app, tight for a loop gone wrong: per route, for the whole Dashboard.
_LIMITS = {"pair": (20, 600.0), "test": (6, 60.0), "read": (240, 60.0), "answer": (60, 60.0), "voice": (30, 60.0), "update": (6, 600.0), "matrix": (600, 60.0)}
_hits: dict[str, list[float]] = {}
_hits_lock = threading.Lock()


def _limited(bucket: str) -> None:
    limit, window = _LIMITS[bucket]
    now = time.monotonic()
    with _hits_lock:
        recent = [t for t in _hits.get(bucket, []) if now - t < window]
        if len(recent) >= limit:
            raise HTTPException(status_code=429, detail="Too many requests; try again shortly")
        recent.append(now)
        _hits[bucket] = recent


async def _body(request: Request, limit: int = MAX_BODY) -> Dict[str, Any]:
    raw = await request.body()
    if len(raw) > limit:
        raise HTTPException(status_code=413, detail="Body too large")
    try:
        value = json.loads(raw.decode("utf-8")) if raw else {}
    except (ValueError, UnicodeDecodeError):
        raise HTTPException(status_code=400, detail="Body is not JSON") from None
    if not isinstance(value, dict):
        raise HTTPException(status_code=400, detail="Body is not a JSON object")
    return value


def _no_store(response: Response) -> None:
    response.headers["Cache-Control"] = "no-store"


def _status() -> Dict[str, Any]:
    info = lib.cli.status()
    info.pop("folder", None)  # a host path is nothing the phone needs
    info["voice"] = lib.gemini.available()  # whether this host has a Google key for the voice companion
    info.update(lib.updater.state())  # version (on disk), running (in this process), auto_restart
    info.update(lib.reply_grace.state())  # how long an answer keeps going after the app leaves
    return info


@router.post("/update")
async def post_update(request: Request, response: Response) -> Dict[str, Any]:
    _no_store(response)
    _limited("update")
    body = await _body(request, MAX_UPDATE_BODY)
    try:
        version = await asyncio.to_thread(lambda: lib.updater.apply(lib.updater.decode(body.get("archive"))))
    except lib.updater.UpdateError as error:
        raise HTTPException(status_code=error.status, detail=str(error), headers={"Cache-Control": "no-store"}) from None
    return {"ok": True, **lib.updater.state(), "version": version}


@router.post("/voice/token")
async def post_voice_token(response: Response) -> Dict[str, Any]:
    _no_store(response)
    _limited("voice")
    try:
        return {"ok": True, **(await asyncio.to_thread(lib.gemini.mint))}
    except lib.gemini.TokenError as error:
        raise HTTPException(status_code=error.status, detail=str(error), headers={"Cache-Control": "no-store"}) from None


@router.get("/voice/modes")
async def get_voice_modes(response: Response) -> Dict[str, Any]:
    _no_store(response)
    _limited("read")
    return {"ok": True, "modes": await asyncio.to_thread(lib.voice_modes.modes)}


@router.post("/voice/qwen-token")
async def post_qwen_token(response: Response) -> Dict[str, Any]:
    _no_store(response)
    _limited("voice")
    try:
        return {"ok": True, **(await asyncio.to_thread(lib.voice_modes.mint_qwen))}
    except lib.gemini.TokenError as error:
        raise HTTPException(status_code=error.status, detail=str(error), headers={"Cache-Control": "no-store"}) from None


@router.post("/voice/gpt-session")
async def post_gpt_session(request: Request, response: Response) -> Dict[str, Any]:
    _no_store(response)
    _limited("voice")
    body = await _body(request, 128 * 1024)
    try:
        return {"ok": True, **(await asyncio.to_thread(lambda: lib.gpt_live.create_session(body)))}
    except lib.gemini.TokenError as error:
        raise HTTPException(status_code=error.status, detail=str(error), headers={"Cache-Control": "no-store"}) from None


@router.websocket("/voice/grok-socket")
async def grok_socket(ws: WebSocket) -> None:
    await lib.grok_live.serve(ws)


# The speech server's warmup may ask for a turn as soon as it starts: its key works from the Dashboard's start.
lib.local_live.start_auth()


@router.websocket("/voice/local-socket")
async def local_socket(ws: WebSocket) -> None:
    await lib.local_live.serve(ws)


def _speech_server(request: Request) -> None:
    lib.local_live.start_auth()
    if not lib.local_live.is_speech_server(request):
        raise HTTPException(status_code=401, detail="The speech server's Local Live key is required", headers={"Cache-Control": "no-store"})


@router.get("/voice/local/v1/models")
async def get_local_models(request: Request, response: Response) -> Dict[str, Any]:
    _no_store(response)
    _speech_server(request)
    return lib.local_live.models()


@router.post("/voice/local/v1/chat/completions")
async def post_local_completion(request: Request) -> Any:
    from fastapi.responses import JSONResponse, StreamingResponse

    _speech_server(request)
    body = await _body(request, lib.local_live.MAX_BODY_BYTES)
    try:
        status, answer = await lib.local_live.completion(body)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error), headers={"Cache-Control": "no-store"}) from None
    except lib.gemini.TokenError:
        raise HTTPException(status_code=429, detail="Too many Local Live turns; try again shortly", headers={"Cache-Control": "no-store"}) from None
    if isinstance(answer, dict):
        return JSONResponse(answer, status_code=status, headers={"Cache-Control": "no-store"})
    return StreamingResponse(answer, media_type="text/event-stream", headers={"Cache-Control": "no-store"})


@router.get("/status")
async def get_status(response: Response) -> Dict[str, Any]:
    _no_store(response)
    _limited("read")
    return {"ok": True, **(await asyncio.to_thread(_status))}


@router.get("/config")
async def get_config(response: Response) -> Dict[str, Any]:
    _no_store(response)
    _limited("read")
    config = await asyncio.to_thread(lib.store.firebase_config)
    if config is None:
        raise HTTPException(status_code=409, detail="google-services.json is missing on the server, or it has no Android app com.pluk.island")
    # "seal": the newest version of the seal this plugin speaks (2: key ids, rotation, sealed phone results)
    return {"ok": True, "firebase": config, "ready": bool(await asyncio.to_thread(lib.store.service_account)) and lib.sealing.available(),
            "seal": 2}


@router.post("/pair")
async def post_pair(request: Request, response: Response) -> Dict[str, Any]:
    _no_store(response)
    _limited("pair")
    body = await _body(request)
    if not lib.sealing.available():
        raise HTTPException(status_code=503, detail="The cryptography library is missing on the server")

    def pair() -> tuple:
        return lib.store.Store().pair(body.get("token"), body.get("name"), body.get("kinds"), body.get("device_id"))

    try:
        device_id, secret = await asyncio.to_thread(pair)
    except lib.store.StoreError as error:
        raise HTTPException(status_code=error.status, detail=str(error)) from None
    reply: Dict[str, Any] = {"ok": True, "device_id": device_id}
    if secret is not None:
        reply["secret"] = secret
    return reply


@router.post("/rotate")
async def post_rotate(request: Request, response: Response) -> Dict[str, Any]:
    _no_store(response)
    _limited("pair")
    body = await _body(request)
    if not lib.sealing.available():
        raise HTTPException(status_code=503, detail="The cryptography library is missing on the server")
    try:
        return await asyncio.to_thread(lambda: lib.store.Store().rotate(body.get("device_id"), body.get("have"),
                                                                       body.get("confirm"), body.get("proof"),
                                                                       offered_at=body.get("t")))
    except lib.store.StoreError as error:
        raise HTTPException(status_code=error.status, detail=str(error)) from None


@router.post("/unpair")
async def post_unpair(request: Request, response: Response) -> Dict[str, Any]:
    _no_store(response)
    _limited("pair")
    body = await _body(request)
    removed = await asyncio.to_thread(lambda: lib.store.Store().unpair(body.get("device_id")))
    if removed:
        try:
            await asyncio.to_thread(lambda: lib.phone_access.cancel_all(str(body.get("device_id"))))
        except Exception:  # noqa: BLE001
            pass
    return {"ok": True, "removed": bool(removed)}


@router.get("/waiting")
async def get_waiting(response: Response) -> Dict[str, Any]:
    _no_store(response)
    _limited("read")
    return {"ok": True, "waiting": await asyncio.to_thread(lambda: lib.store.Store().waiting_list())}


@router.post("/test")
async def post_test(request: Request, response: Response) -> Dict[str, Any]:
    _no_store(response)
    _limited("test")
    body = await _body(request)
    device_id = body.get("device_id")
    if not isinstance(device_id, str) or device_id not in await asyncio.to_thread(lambda: lib.store.Store().devices()):
        raise HTTPException(status_code=404, detail="This device is not paired")
    # {"call": true}: a test call, on the phone's call path (its call channel, its full screen)
    event = lib.cli.test_call_event() if body.get("call") is True else lib.cli.test_event()
    result = await asyncio.to_thread(lambda: lib.delivery.deliver(event, only_device=device_id))
    return {"ok": result["sent"] == 1, "error": result["error"]}


@router.get("/settings")
async def get_settings(response: Response) -> Dict[str, Any]:
    _no_store(response)
    _limited("read")
    settings = await asyncio.to_thread(lambda: lib.store.Store().settings())
    return _shown_settings(settings)


def _shown_settings(settings: Dict[str, Any]) -> Dict[str, Any]:
    return {"ok": True, "calls": settings["calls"], "ask_handoff": settings["ask_handoff"], "daily_limit": settings["daily_limit"],
            "quiet": settings["quiet"], "event_reminders": settings["event_reminders"], "inbox_push": settings["inbox_push"],
            "calls_off": settings["calls_off"]}


@router.post("/settings")
async def post_settings(request: Request, response: Response) -> Dict[str, Any]:
    _no_store(response)
    _limited("pair")
    body = await _body(request)
    calls, ask = body.get("calls"), body.get("ask_handoff")
    limit, quiet, reminders, zone = body.get("daily_limit"), body.get("quiet"), body.get("event_reminders"), body.get("zone")
    calls_off, inbox_push = body.get("calls_off"), body.get("inbox_push")
    if (all(v is None for v in (calls, ask, limit, quiet, reminders, calls_off, inbox_push))
            or any(v is not None and not isinstance(v, bool) for v in (calls, ask, reminders, inbox_push))):
        raise HTTPException(status_code=400, detail="`calls`, `ask_handoff`, `event_reminders` and `inbox_push` must be true or false")
    if zone is not None and not isinstance(zone, str):
        raise HTTPException(status_code=400, detail="`zone` is a time zone's name")

    def change() -> Dict[str, Any]:
        store = lib.store.Store()
        if calls is not None:
            store.set_calls(calls)
        if ask is not None:
            store.set_ask_handoff(ask)
        store.set_quiet(limit, quiet, reminders, zone, inbox_push)
        if calls_off is not None:
            store.set_calls_off(calls_off)
        return store.settings()

    try:
        settings = await asyncio.to_thread(change)
    except lib.store.StoreError as error:
        raise HTTPException(status_code=400, detail=str(error)) from None
    return _shown_settings(settings)


# ------------------------------------------------------------ artifacts
# What a profile's chats produced, read from its state.db (read only) by artifacts_index.py, taken from Hermes
# Conduit's notifier plugin (MIT, (c) 2026 Hermes Conduit contributors). Paged by message id: `before` is the previous
# page's next_before. One chat: its session ids as `session_id` (the chats it continues are read with it).
ARTIFACTS_MAX_SESSIONS = 16
ARTIFACTS_TIMEOUT_S = 25.0
_artifacts_slots = threading.BoundedSemaphore(2)


def _profile_home(profile: str):
    """A profile's Hermes home, as Hermes names it ("default" is the root)."""
    name = lib.events.profile_name(profile)
    try:
        from hermes_cli.profiles import get_profile_dir

        return get_profile_dir(name)
    except Exception:  # noqa: BLE001 - an older Hermes, or tests
        root = lib.store.hermes_root()
        return root if name == "default" else root / "profiles" / name.lower()


def read_artifacts(profile: str, *, before: Any = None, session_ids: Any = None, kind: Any = None, q: Any = "",
                   limit: Any = None, missing: Any = None) -> Dict[str, Any]:
    index = lib.artifacts_index
    if kind not in (None, "") and kind not in index.GROUPS:
        raise HTTPException(status_code=400, detail="kind is images, videos, audios, pages, files or links")
    if missing not in (None, "", "show", "hide"):
        raise HTTPException(status_code=400, detail="missing is show or hide")
    ids = [s.strip() for s in (session_ids or []) if isinstance(s, str) and s.strip() and len(s) <= 200][:ARTIFACTS_MAX_SESSIONS]
    if session_ids and not ids:
        return {"items": [], "next_before": None}  # a chat no id can name: never every chat instead
    try:
        conn = index.open_db(_profile_home(profile))
    except FileNotFoundError:
        return {"items": [], "next_before": None}
    try:
        return index.list_artifacts(conn, before=before, session_ids=ids, group=kind or None, query=q or "",
                                    limit=index.DEFAULT_LIMIT if limit is None else limit,
                                    include_missing=missing != "hide")
    finally:
        conn.close()


@router.get("/artifacts")
async def get_artifacts(response: Response, profile: str = "default", before: int | None = None,
                        session_id: list[str] | None = Query(None), kind: str | None = None, q: str | None = None,
                        limit: int | None = None, missing: str | None = None) -> Dict[str, Any]:
    _no_store(response)
    _limited("read")
    if not _artifacts_slots.acquire(blocking=False):
        raise HTTPException(status_code=503, detail="Still reading artifacts; try again shortly")
    try:
        page = await asyncio.wait_for(asyncio.to_thread(lambda: read_artifacts(
            profile, before=before, session_ids=session_id, kind=kind, q=q, limit=limit, missing=missing)),
            timeout=ARTIFACTS_TIMEOUT_S)
    except asyncio.TimeoutError:
        raise HTTPException(status_code=504, detail="Reading artifacts took too long") from None
    finally:
        _artifacts_slots.release()
    return {"ok": True, **page}


# ------------------------------------------------------------ the agent's memory, entry by entry
# memory_files.py: reads both files of a profile; a change goes through Hermes' own MemoryStore (its lock, its limits,
# its scan of new text), the same rules the agent obeys. `entry` names the exact entry the app showed.


def _memory_profile(value: Any) -> str:
    return value if isinstance(value, str) and value else "default"


@router.get("/memory")
async def get_memory(response: Response, profile: str = "default") -> Dict[str, Any]:
    _no_store(response)
    _limited("read")
    home = _profile_home(_memory_profile(profile))
    return {"ok": True, **await asyncio.to_thread(lambda: lib.memory_files.read(home))}


@router.post("/memory")
async def post_memory(request: Request, response: Response) -> Dict[str, Any]:
    """{profile, target: memory|user, action: add|replace|remove, entry?, text?}: the files as they are after it."""
    _no_store(response)
    _limited("answer")
    body = await _body(request)
    home = _profile_home(_memory_profile(body.get("profile")))
    try:
        return await asyncio.to_thread(lambda: lib.memory_files.change(home, body))
    except lib.memory_files.MemoryError_ as error:
        raise HTTPException(status_code=error.status, detail=str(error)) from None
    except Exception as error:  # noqa: BLE001 - e.g. Hermes refusing to switch profile scope in this process
        raise HTTPException(status_code=409, detail=f"Hermes did not take the change: {type(error).__name__}") from None


# ------------------------------------------------------------ reply speed
# reply_speed.py (after Hermes Conduit's notifier, MIT): each turn's output tokens over the time the model spent writing.


@router.get("/reply-speed")
async def get_reply_speed(response: Response, session_id: str, profile: str = "default") -> Dict[str, Any]:
    _no_store(response)
    _limited("read")
    home = _profile_home(_memory_profile(profile))
    turns = await asyncio.to_thread(lambda: lib.reply_speed.ReplySpeedStore(home).recent(session_id))
    return {"ok": True, "tokens_per_s": turns[0]["tokens_per_s"] if turns else None, "turns": turns}


# ------------------------------------------------------------ chat categories
# chat_categories.py (after Hermes Conduit's, MIT): the user's folders for their chats, the same on every device.
_categories_lock = threading.Lock()


@router.get("/chat-categories")
async def get_chat_categories(response: Response) -> Dict[str, Any]:
    _no_store(response)
    _limited("read")
    return {"ok": True, **await asyncio.to_thread(lambda: lib.chat_categories.read(lib.store.data_dir()))}


@router.post("/chat-categories")
async def post_chat_categories(request: Request, response: Response) -> Dict[str, Any]:
    _no_store(response)
    _limited("answer")
    body = await _body(request, limit=512 * 1024)

    def save() -> Dict[str, Any]:
        with _categories_lock:
            return lib.chat_categories.write(lib.store.data_dir(), body)

    try:
        return {"ok": True, **await asyncio.to_thread(save)}
    except lib.chat_categories.CategoryError as error:
        raise HTTPException(status_code=error.status, detail=str(error)) from None


# ------------------------------------------------------------ a chat's Kanban cards
# chat_tasks.py (after Hermes Conduit's notifier, MIT): the cards a chat put on the boards, for the line above the
# composer ("Kanban · 2 of 10 running"). Read when an app asks, while that chat shows.
CHAT_TASKS_TIMEOUT_S = 10.0


@router.get("/chat-tasks")
async def get_chat_tasks(response: Response, profile: str = "default", session_id: str = "") -> Dict[str, Any]:
    _no_store(response)
    _limited("read")
    home = _profile_home(_memory_profile(profile))
    try:
        return {"ok": True, **await asyncio.wait_for(asyncio.to_thread(lambda: lib.chat_tasks.read(home, session_id)), timeout=CHAT_TASKS_TIMEOUT_S)}
    except asyncio.TimeoutError:
        raise HTTPException(status_code=504, detail="Reading the chat's Kanban cards took too long") from None
    except lib.chat_tasks.ChatTasksError as error:
        raise HTTPException(status_code=error.status, detail=str(error)) from None


# ------------------------------------------------------------ context before the first message
# context_baseline.py (after Hermes Conduit's notifier, MIT): Hermes' `prompt-size` for the profile, in a process of its
# own, against the model's window; asked by the apps' context ring for a chat that has no message yet.
_baseline_slots = threading.BoundedSemaphore(2)


@router.get("/context/baseline")
async def get_context_baseline(response: Response, profile: str = "default", model: str = "", provider: str = "") -> Dict[str, Any]:
    _no_store(response)
    _limited("read")
    if not _baseline_slots.acquire(blocking=False):
        raise HTTPException(status_code=503, detail="Still measuring; try again shortly")
    home = _profile_home(_memory_profile(profile))
    try:
        return {"ok": True, **await asyncio.wait_for(asyncio.to_thread(lambda: lib.context_baseline.read(home, model, provider)), timeout=60.0)}
    except asyncio.TimeoutError:
        raise HTTPException(status_code=504, detail="Measuring the context took too long") from None
    except lib.context_baseline.BaselineError as error:
        raise HTTPException(status_code=error.status, detail=str(error)) from None
    finally:
        _baseline_slots.release()


# ------------------------------------------------------------ suggested replies and step summaries
# Hermes' own /btw answer about a chat, to the app that asked only (side.py; predict.py and the idea from Hermes
# Conduit's notifier plugin, MIT, (c) 2026 Hermes Conduit contributors). Only when the app asks: nothing runs alone.
SIDE_MAX_BODY = 6 * 40_000 + 1024
SIDE_WAIT_S = 90.0


async def _side(question: str, body: Dict[str, Any], wait_s: float) -> str:
    profile = body.get("profile") if isinstance(body.get("profile"), str) else "default"
    session_id = body.get("session_id")
    try:
        return await asyncio.wait_for(asyncio.to_thread(
            lambda: lib.side.ask(question, session_id, _profile_home(profile))), timeout=wait_s + 1.0)
    except asyncio.TimeoutError:
        raise HTTPException(status_code=504, detail="The answer took too long") from None
    except lib.side.SideError as error:
        raise HTTPException(status_code=error.status, detail=str(error)) from None


@router.post("/predict")
async def post_predict(request: Request, response: Response) -> Dict[str, Any]:
    """{profile, session_id, count?, language?, custom_instructions?}: up to `count` replies the user may send next."""
    _no_store(response)
    _limited("answer")
    body = await _body(request)
    try:
        asked = lib.predict.parse({**body, "kind": "replies", "model": "chat"})
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from None
    text = await _side(lib.predict.question(asked), {**body, "session_id": asked.session_id}, asked.wait_s)
    return {"ok": True, **lib.predict.answer(asked, text)}


@router.post("/side-question")
async def post_side_question(request: Request, response: Response) -> Dict[str, Any]:
    """{profile, session_id, question}: Hermes' answer about that chat."""
    _no_store(response)
    _limited("answer")
    body = await _body(request, SIDE_MAX_BODY)
    question = body.get("question")
    if not isinstance(question, str) or not question.strip() or len(question) > lib.side.MAX_QUESTION_CHARS:
        raise HTTPException(status_code=400, detail="question must be text of at most 40000 characters")
    return {"ok": True, "answer": await _side(question, body, SIDE_WAIT_S)}


@router.post("/pair-desktop")
async def post_pair_desktop(request: Request, response: Response) -> Dict[str, Any]:
    """{key_hash, code, state}: the phone, signed in, leaves the PC's one-time code under its pairing secret's hash."""
    _no_store(response)
    _limited("pair")
    if not PAIRING_READY:
        raise HTTPException(status_code=501, detail="This Hermes cannot pair a computer this way")
    body = await _body(request)
    try:
        lib.pairing.deposit(body.get("key_hash"), body.get("code"), body.get("state"))
    except lib.pairing.PairingError as error:
        raise HTTPException(status_code=error.status, detail=str(error)) from None
    return {"ok": True}


@router.get("/pair-desktop/claim")
async def get_pair_desktop_claim(request: Request, response: Response) -> Dict[str, Any]:
    """The PC, with its pairing secret as bearer token (the only credential this route takes), takes its code once."""
    _no_store(response)
    _limited("read")
    found = lib.pairing.claim(lib.pairing.bearer(request))
    if found is None:
        raise HTTPException(status_code=404, detail="Nothing waits for this pairing")
    return {"ok": True, **found}


# ------------------------------------------------------------ the agent uses the phone (phone_access.py)
# The idea comes from Nous' Hermes Mobile (hermes-mobile-app-connector, MIT); this code is ours.


def _phone_sweep() -> None:
    """Expired phone results go on every /phone/ route, not only when someone reads them (phone_access.sweep)."""
    lib.phone_access.sweep()


def _phone_error(error: Exception) -> HTTPException:
    return HTTPException(status_code=getattr(error, "status", 400), detail=str(error))


@router.get("/phone/rights")
async def get_phone_rights(response: Response, device_id: str = Query(default="")) -> Dict[str, Any]:
    _no_store(response)
    await asyncio.to_thread(_phone_sweep)
    _limited("read")
    return {"ok": True, "rights": await asyncio.to_thread(lambda: lib.phone_access.rights_of(device_id)),
            "known": list(lib.phone_access.RIGHTS)}


@router.post("/phone/rights")
async def post_phone_rights(request: Request, response: Response) -> Dict[str, Any]:
    """{device_id, profile, rights: [...]}: the whole list this phone gives this agent now."""
    _no_store(response)
    await asyncio.to_thread(_phone_sweep)
    _limited("answer")
    body = await _body(request)
    try:
        chosen = await asyncio.to_thread(lambda: lib.phone_access.set_rights(body.get("device_id"), body.get("profile"), body.get("rights")))
    except lib.phone_access.PhoneError as error:
        raise _phone_error(error) from None
    return {"ok": True, "rights": chosen}


@router.post("/phone/pending")
async def post_phone_pending(request: Request, response: Response) -> Dict[str, Any]:
    """{device_id, can?: [operations]}: what this phone may do now, handed to it."""
    _no_store(response)
    await asyncio.to_thread(_phone_sweep)
    _limited("read")
    body = await _body(request)
    try:
        rows = await asyncio.to_thread(lambda: lib.phone_access.pending(body.get("device_id"), body.get("can")))
    except lib.phone_access.PhoneError as error:
        raise _phone_error(error) from None
    return {"ok": True, "requests": rows}


@router.post("/phone/results/{ident}")
async def post_phone_result(ident: str, request: Request, response: Response) -> Dict[str, Any]:
    """{device_id, outcome: succeeded | failed | unavailable, result?, error?}."""
    _no_store(response)
    await asyncio.to_thread(_phone_sweep)
    _limited("answer")
    body = await _body(request, lib.sealing.MAX_RESULT_CHARS + lib.phone_access.MAX_RESULT_BYTES + 4096)
    try:
        await asyncio.to_thread(lambda: lib.phone_access.complete(body.get("device_id"), ident, body.get("outcome"),
                                                                  body.get("result"), body.get("error") or "",
                                                                  sealed=body.get("sealed")))
    except lib.phone_access.PhoneError as error:
        raise _phone_error(error) from None
    return {"ok": True}


# ------------------------------------------------------------ the task list and the calendar (the Brief's Today card)


def _todo_error(error: Exception) -> HTTPException:
    return HTTPException(status_code=getattr(error, "status", 400), detail=str(error))


@router.post("/pc-work")
async def post_pc_work(request: Request, response: Response) -> Dict[str, Any]:
    _no_store(response)
    _limited("read")
    body = await _body(request)
    try:
        return {"ok": True, "work": await asyncio.to_thread(lambda: lib.pc_work.ask(body))}
    except lib.pc_work.PcWorkError as error:
        raise HTTPException(status_code=400, detail=str(error), headers={"Cache-Control": "no-store"}) from None


@router.post("/pc-work/result")
async def post_pc_work_result(request: Request, response: Response) -> Dict[str, Any]:
    _no_store(response)
    _limited("answer")
    body = await _body(request)
    return {"ok": await asyncio.to_thread(lambda: lib.pc_work.result(body))}  # false: that work is no longer kept


@router.get("/todos")
async def get_todos(response: Response) -> Dict[str, Any]:
    _no_store(response)
    _limited("read")
    return {"ok": True, "items": await asyncio.to_thread(lib.todos.items)}


@router.post("/todos")
async def post_todo(request: Request, response: Response) -> Dict[str, Any]:
    _no_store(response)
    _limited("answer")
    body = await _body(request)
    try:
        item = await asyncio.to_thread(lambda: lib.todos.add(body.get("text"), body.get("due"), body.get("zone"), by="app"))
    except lib.todos.TodoError as error:
        raise _todo_error(error) from None
    return {"ok": True, "item": item}


@router.post("/todos/{ident}")
async def change_todo(ident: str, request: Request, response: Response) -> Dict[str, Any]:
    _no_store(response)
    _limited("answer")
    body = await _body(request)
    if not any(k in body for k in ("done", "text", "due")):
        raise HTTPException(status_code=400, detail="nothing to change")
    try:
        item = await asyncio.to_thread(lambda: lib.todos.change(ident, done=body.get("done"), text=body.get("text"),
                                                                 due=body["due"] if "due" in body else "keep", zone=body.get("zone")))
    except lib.todos.TodoError as error:
        raise _todo_error(error) from None
    return {"ok": True, "item": item}


@router.delete("/todos/{ident}")
async def delete_todo(ident: str, response: Response) -> Dict[str, Any]:
    _no_store(response)
    _limited("answer")
    if not await asyncio.to_thread(lambda: lib.todos.remove(ident)):
        raise HTTPException(status_code=404, detail="no such item")
    return {"ok": True}


def _form_error(error: Exception) -> HTTPException:
    return HTTPException(status_code=getattr(error, "status", 400), detail=str(error))


@router.get("/forms")
async def get_forms(response: Response, session_id: str = Query(default=""), status: str = Query(default="")) -> Dict[str, Any]:
    _no_store(response)
    _limited("read")
    try:
        rows = await asyncio.to_thread(lambda: lib.question_forms.listed(session_id=session_id or None, status=status or None))
    except lib.question_forms.FormError as error:
        raise _form_error(error) from None
    return {"ok": True, "forms": rows[-200:]}


@router.post("/forms/{ident}/answer")
async def post_form_answer(ident: str, request: Request, response: Response) -> Dict[str, Any]:
    _no_store(response)
    _limited("answer")
    body = await _body(request)
    try:
        form, new = await asyncio.to_thread(lambda: lib.question_forms.answer(
            ident, body.get("answer_id"), body.get("selected_options"), body.get("free_text"), user="dashboard"))
    except lib.question_forms.FormError as error:
        raise _form_error(error) from None
    if new:
        # its notification goes off the other phones
        try:
            lib.delivery.enqueue(lib.question_forms.closed_event(form))
        except Exception:  # noqa: BLE001
            pass
    return {"ok": True, "form": form, "new": new}


@router.post("/forms/{ident}/opened")
async def post_form_opened(ident: str, response: Response) -> Dict[str, Any]:
    _no_store(response)
    _limited("answer")
    return {"ok": True, "marked": await asyncio.to_thread(lambda: lib.question_forms.opened(ident))}


@router.post("/turn-note")
async def post_turn_note(request: Request, response: Response) -> Dict[str, Any]:
    _no_store(response)
    _limited("answer")
    body = await _body(request)
    if not await asyncio.to_thread(lambda: lib.turn_notes.ready(body.get("profile"))):
        return {"ok": True, "applied": False}
    try:
        if "session_id" in body and "digest" not in body:
            await asyncio.to_thread(lambda: lib.turn_notes.put_session(body.get("session_id"), body.get("note")))
        else:
            await asyncio.to_thread(lambda: lib.turn_notes.put(body.get("digest"), body.get("note")))
    except lib.turn_notes.NoteError as error:
        raise HTTPException(status_code=400, detail=str(error)) from None
    return {"ok": True, "applied": True}


# ------------------------------------------------------------ watches, keep in mind, goals, a topic in every memory
# (ideas from Redde, goosehouse-llc/redde; watches.py, keep_in_mind.py, goals.py)


@router.get("/watches")
async def get_watches(response: Response) -> Dict[str, Any]:
    _no_store(response)
    _limited("read")
    return {"ok": True, "watches": await asyncio.to_thread(lambda: lib.store.Store().settings()["watches"])}


@router.post("/watches")
async def post_watches(request: Request, response: Response) -> Dict[str, Any]:
    """{job_id, watch: true | false}."""
    _no_store(response)
    _limited("answer")
    body = await _body(request)
    if not isinstance(body.get("watch"), bool):
        raise HTTPException(status_code=400, detail="`watch` is true or false")
    try:
        await asyncio.to_thread(lambda: lib.store.Store().set_watch(body.get("job_id"), body["watch"]))
    except lib.store.StoreError as error:
        raise HTTPException(status_code=error.status, detail=str(error)) from None
    return {"ok": True, "watches": await asyncio.to_thread(lambda: lib.store.Store().settings()["watches"])}


@router.get("/keep-in-mind")
async def get_keep_in_mind(response: Response) -> Dict[str, Any]:
    _no_store(response)
    _limited("read")
    return {"ok": True, "facts": await asyncio.to_thread(lib.keep_in_mind.facts)}


@router.post("/keep-in-mind")
async def post_keep_in_mind(request: Request, response: Response) -> Dict[str, Any]:
    """{action: add, text} or {action: remove, id}: the list after it."""
    _no_store(response)
    _limited("answer")
    body = await _body(request)
    try:
        if body.get("action") == "add":
            rows = await asyncio.to_thread(lambda: lib.keep_in_mind.add(body.get("text")))
        elif body.get("action") == "remove":
            rows = await asyncio.to_thread(lambda: lib.keep_in_mind.remove(body.get("id")))
        else:
            raise HTTPException(status_code=400, detail="`action` is add or remove")
    except lib.keep_in_mind.FactError as error:
        raise HTTPException(status_code=400, detail=str(error)) from None
    return {"ok": True, "facts": rows}


@router.get("/goals")
async def get_goals(response: Response) -> Dict[str, Any]:
    _no_store(response)
    _limited("read")
    return {"ok": True, "goals": await asyncio.to_thread(lib.goals.goals)}


@router.post("/goals")
async def post_goals(request: Request, response: Response) -> Dict[str, Any]:
    """{action: tick, goal_id, step_id, done} or {action: remove, goal_id}: the goals after it."""
    _no_store(response)
    _limited("answer")
    body = await _body(request)
    try:
        if body.get("action") == "tick":
            await asyncio.to_thread(lambda: lib.goals.tick(body.get("goal_id"), body.get("step_id"), body.get("done")))
        elif body.get("action") == "remove":
            await asyncio.to_thread(lambda: lib.goals.remove(body.get("goal_id")))
        else:
            raise HTTPException(status_code=400, detail="`action` is tick or remove")
    except lib.goals.GoalError as error:
        raise HTTPException(status_code=400, detail=str(error)) from None
    return {"ok": True, "goals": await asyncio.to_thread(lib.goals.goals)}


def _all_profiles() -> list:
    """default, then every profile Hermes has a folder for."""
    root = _profile_home("default")
    names = ["default"]
    try:
        names += sorted(p.name for p in (root / "profiles").iterdir() if p.is_dir() and lib.events.profile_name(p.name) == p.name)
    except OSError:
        pass
    return names


@router.get("/memory/search")
async def search_memory(response: Response, q: str = Query(..., min_length=2, max_length=80)) -> Dict[str, Any]:
    """A topic in every agent's memory: each entry that names it, to forget the ones the user ticks (POST /memory remove)."""
    _no_store(response)
    _limited("read")
    needle = " ".join(q.split()).casefold()

    def find() -> list:
        hits = []
        for profile in _all_profiles():
            try:
                read = lib.memory_files.read(_profile_home(profile))
            except Exception:  # noqa: BLE001 - one profile that cannot be read does not hide the others
                continue
            for target in lib.memory_files.TARGETS:
                for entry in (read.get(target) or {}).get("entries") or []:
                    if needle in entry.casefold():
                        hits.append({"profile": profile, "target": target, "entry": entry})
                        if len(hits) >= 100:
                            return hits
        return hits

    return {"ok": True, "hits": await asyncio.to_thread(find)}


@router.post("/seen")
async def post_seen(request: Request, response: Response) -> Dict[str, Any]:
    """A conversation was read on one device: its reply notification goes off the others. Only the ids travel."""
    _no_store(response)
    _limited("answer")
    body = await _body(request)
    profile, session_id = body.get("profile"), body.get("session_id")
    if not isinstance(profile, str) or not lib.events.routing_id(session_id) or lib.events.profile_name(profile) != profile:
        raise HTTPException(status_code=400, detail="`profile` and `session_id` name a conversation")
    event = lib.events.build(lib.events.SEEN, identifier=lib.events.event_id("seen", profile, session_id, int(__import__("time").time() // 30)),
                             profile=profile, session_id=session_id)
    # the device that read it (device_id, optional) is not woken for its own read (Conduit 0.313.0)
    sender = body.get("device_id") if isinstance(body.get("device_id"), str) and body.get("device_id") else None
    result = await asyncio.to_thread(lambda: lib.delivery.deliver(event, skip_device=sender))
    # kept a while for the PC, which asks for it (GET /seen) while it shows notifications
    await asyncio.to_thread(lambda: lib.store.Store().note_seen(profile, session_id))
    return {"ok": True, "sent": result["sent"]}


@router.get("/calendar")
async def get_calendar(response: Response, start: str = Query(..., max_length=40), end: str = Query(..., max_length=40)) -> Dict[str, Any]:
    _no_store(response)
    _limited("read")
    from datetime import datetime

    try:
        if datetime.fromisoformat(start.replace("Z", "+00:00")) >= datetime.fromisoformat(end.replace("Z", "+00:00")):
            raise ValueError
    except ValueError:
        raise HTTPException(status_code=400, detail="`start` and `end` must be ISO times, start first") from None
    try:
        answer = await asyncio.to_thread(lambda: lib.calendar_today.read(start, end))
    except Exception:  # noqa: BLE001 - the skill failed or took too long: the Brief says it could not read
        answer = {"connected": True, "events": [], "failed": True}
    return {"ok": True, **answer}


@router.get("/calls")
async def get_calls(response: Response, after: float = 0.0) -> Dict[str, Any]:
    """The calls Hermes made after `after` (seconds since 1970): the Island rings for each, as the phone does."""
    _no_store(response)
    _limited("read")
    rows = await asyncio.to_thread(lambda: lib.store.Store().calls_after(after))
    return {"ok": True, "calls": rows, "now": time.time()}


@router.post("/call-answered")
async def post_call_answered(request: Request, response: Response) -> Dict[str, Any]:
    """{id}: the user picked up this call, on the phone or the PC; that agent may ring again after a minute."""
    _no_store(response)
    _limited("answer")
    body = await _body(request)
    return {"ok": True, "answered": await asyncio.to_thread(lambda: lib.store.Store().call_answered(body.get("id")))}


@router.get("/seen")
async def get_seen(response: Response, after: float = 0.0) -> Dict[str, Any]:
    """The conversations read on another device after `after`: the PC takes their notification off too."""
    _no_store(response)
    _limited("read")
    rows = await asyncio.to_thread(lambda: lib.store.Store().seen_after(after))
    return {"ok": True, "seen": rows, "now": time.time()}


@router.get("/signin-health")
async def get_signin_health(response: Response) -> Dict[str, Any]:
    """Why the apps get signed out: whether the password sign-in has a fixed key, and the Dashboard's newest refusals
    (time, kind and short reason only, from its audit log)."""
    _no_store(response)
    _limited("read")
    from hermes_constants import get_hermes_home

    report = await asyncio.to_thread(lambda: lib.signin_key.health(get_hermes_home()))
    return {"ok": True, **report}


@router.get("/mutes")
async def get_mutes(response: Response) -> Dict[str, Any]:
    _no_store(response)
    _limited("read")
    rows = await asyncio.to_thread(lambda: lib.store.Store().mutes())
    out = []
    for key, until in rows.items():
        profile, _, session_id = key.partition("\u0000")
        out.append({"profile": profile, "session_id": session_id, "until": until})
    return {"ok": True, "mutes": out}


@router.post("/in-use")
async def post_in_use(request: Request, response: Response) -> Dict[str, Any]:
    """{device: "island" | "cockpit", hold_s: 0..600}: the user is at the computer for that long (0: no longer), so a
    chat's reply sends no push to the phone meanwhile (in_use.py, after Hermes Conduit's; MIT)."""
    _no_store(response)
    _limited("read")
    body = await _body(request)
    try:
        device, hold = lib.in_use.parse(body)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from None
    held = await asyncio.to_thread(lambda: lib.in_use.mark(lib.store.data_dir(), device, hold))
    return {"ok": True, "in_use": held}


@router.get("/received")
async def get_received(response: Response, limit: int = Query(200)) -> Dict[str, Any]:
    """What the scheduled jobs sent to the Inbox, on every profile, newest first (received.py)."""
    _no_store(response)
    _limited("read")
    return {"ok": True, **await asyncio.to_thread(lambda: lib.received.listing(limit))}


@router.post("/received/read")
async def post_received_read(request: Request, response: Response) -> Dict[str, Any]:
    """{session_id, read?: true}: one run read or unread."""
    _no_store(response)
    _limited("answer")
    body = await _body(request)
    try:
        took = await asyncio.to_thread(lambda: lib.received.set_read(body.get("session_id"), body.get("read", True)))
    except lib.received.ReceivedError as error:
        raise HTTPException(status_code=error.status, detail=str(error)) from None
    return {"ok": True, **took}


@router.post("/received/remove")
async def post_received_remove(request: Request, response: Response) -> Dict[str, Any]:
    """{session_id}: one run out of the list; its session stays out of the apps' Sessions list."""
    _no_store(response)
    _limited("answer")
    body = await _body(request)
    try:
        took = await asyncio.to_thread(lambda: lib.received.remove(body.get("session_id")))
    except lib.received.ReceivedError as error:
        raise HTTPException(status_code=error.status, detail=str(error)) from None
    return {"ok": True, **took}


@router.get("/cron-act")
async def get_cron_act(response: Response) -> Dict[str, Any]:
    """The scheduled jobs delivered to a Bot Chat that the bot acts on; any other just shows its report there, with no
    model call (cron_bot_chat.py, after Hermes Conduit's; MIT). [supported]: whether this Hermes can show a note."""
    _no_store(response)
    _limited("read")
    acting = await asyncio.to_thread(lambda: sorted(lib.store.Store().cron_act()))
    return {"ok": True, "act": acting, "supported": lib.cron_bot_chat.supported()}


@router.post("/cron-act")
async def post_cron_act(request: Request, response: Response) -> Dict[str, Any]:
    """{job_id, act: true | false}: the bot acts on this job's reports (a turn), or they just show in its Bot Chat."""
    _no_store(response)
    _limited("answer")
    body = await _body(request)
    act = body.get("act")
    if not isinstance(act, bool):
        raise HTTPException(status_code=400, detail="`act` is true or false")
    try:
        await asyncio.to_thread(lambda: lib.store.Store().set_cron_act(body.get("job_id"), act))
    except lib.store.StoreError as error:
        raise HTTPException(status_code=error.status, detail=str(error)) from None
    return {"ok": True, "act": act}


# How long a mute lasts, as the apps offer it (minutes; 0 is until unmuted).
MUTE_SPANS = {15, 60, 24 * 60, 0}


@router.post("/mute")
async def post_mute(request: Request, response: Response) -> Dict[str, Any]:
    """{profile, session_id, minutes: 15 | 60 | 1440 | 0 (until unmuted)} mutes a chat; {..., minutes: null} unmutes it."""
    _no_store(response)
    _limited("answer")
    body = await _body(request)
    profile = body.get("profile") if isinstance(body.get("profile"), str) else "default"
    session_id = body.get("session_id")
    minutes = body.get("minutes")
    if minutes is not None and (isinstance(minutes, bool) or minutes not in MUTE_SPANS):
        raise HTTPException(status_code=400, detail="`minutes` is 15, 60, 1440, 0 (until unmuted) or null (unmute)")
    until = None if minutes is None else (0.0 if minutes == 0 else time.time() + minutes * 60)
    try:
        await asyncio.to_thread(lambda: lib.store.Store().set_mute(profile, session_id, until))
    except lib.store.StoreError as error:
        raise HTTPException(status_code=error.status, detail=str(error)) from None
    return {"ok": True, "until": until}


@router.get("/telegram")
async def get_telegram(response: Response) -> Dict[str, Any]:
    """The user's Telegram application keys, for a device of theirs that has none yet. They are the user's own, kept on
    their own server, and only a signed-in Dashboard session reads them."""
    _no_store(response)
    _limited("read")
    settings = await asyncio.to_thread(lambda: lib.store.Store().settings())
    return {"ok": True, "telegram": settings["telegram"]}


@router.post("/telegram")
async def post_telegram(request: Request, response: Response) -> Dict[str, Any]:
    _no_store(response)
    _limited("pair")
    body = await _body(request)
    try:
        await asyncio.to_thread(lambda: lib.store.Store().set_telegram(body))
    except lib.store.StoreError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
    return {"ok": True}


# The longest command the notification shows whole, and so the longest that can be allowed from it.
APPROVE_COMMAND_CHARS = 300


def deny_here(entry: Dict[str, Any], reason: str, choice: str = "deny") -> bool:
    """Answers the approval [entry] names where this process can reach it: Hermes' own approval queue (a session the
    Dashboard's TUI gateway runs), else the session's own prompts (Hermes 1.0 runs the chats on a session authority,
    whose approvals are not in that queue: the phone's card answered "elsewhere" for a turn begun in the Cockpit,
    2026-12-27). Allowing ("once") reaches only the approval with the very same command."""
    return _queue_answer(entry, reason, choice) or _session_answer(entry, choice)


def _session_answer(entry: Dict[str, Any], choice: str) -> bool:
    """Through the session itself (`approval.pending` / `approval.respond`, or the authority's prompts), the way the
    Work panel's Approve does (pulse/work_broker.py). Only the approval with the same command, or the only one."""
    import logging

    log = logging.getLogger(__name__)
    session_id = entry.get("session_id")
    if not isinstance(session_id, str) or not session_id:
        return False
    try:
        broker = importlib.import_module(f"{_PACKAGE}.pulse.work_broker").Broker(_profile_home(str(entry.get("profile") or "default")))
        pending = [p for p in broker.approvals(session_id, fresh=True) if isinstance(p, dict)]
    except Exception as error:  # noqa: BLE001 - no session host here, or the session is not live in it
        log.info("pluk_notify: an approval's session could not be read here (%s)", type(error).__name__)
        return False
    command = entry.get("command") or ""
    same = [p for p in pending if str(p.get("command") or "")[:4000] == command]
    if len(same) != 1 and (choice == "once" or len(pending) != 1):
        # "once" allows a command: only the very one the user read, never "the only one waiting" (an old row, and
        # another command waiting by now, would be allowed unseen). A refusal may fall on the only one: it runs nothing.
        log.info("pluk_notify: an approval answered from the app matched %d of %d waiting", len(same), len(pending))
        return False  # cannot tell which one is meant: never guess on a decision
    target = same[0] if len(same) == 1 else pending[0]
    request_id = target.get("request_id")
    if not isinstance(request_id, str) or not request_id:
        return False
    try:
        return bool(broker.answer_approval(session_id, request_id, "once" if choice == "once" else "deny"))
    except Exception as error:  # noqa: BLE001
        log.warning("pluk_notify: Hermes did not take an approval's answer (%s)", type(error).__name__)
        return False


def _queue_answer(entry: Dict[str, Any], reason: str, choice: str = "deny") -> bool:
    """Denies the approval [entry] names if it waits in THIS process (a session the Dashboard itself runs). One that
    waits in another process (a profile's own gateway serving Telegram) is not reachable from here: False, and the
    app then says to answer it where its conversation runs. Uses Hermes' own approval queue, the way its
    `approval.respond` does; when several approvals wait on the session, only the one with the same command."""
    session_key = entry.get("session_key")
    if not isinstance(session_key, str) or not session_key:
        return False
    try:
        from tools import approval
    except Exception:  # noqa: BLE001 - not a Hermes process (tests), or an older Hermes
        return False
    try:
        pending = approval.list_gateway_approvals(session_key)
    except Exception:  # noqa: BLE001
        return False
    if not pending:
        return False
    command = entry.get("command") or ""
    same = [p for p in pending if isinstance(p, dict) and str(p.get("command") or "")[:4000] == command]
    if len(same) != 1 and (choice == "once" or len(pending) != 1):
        return False  # cannot tell which one is meant: never guess on a decision; "once" needs the very command read
    target = same[0] if len(same) == 1 else pending[0]
    request_id = target.get("request_id") if isinstance(target.get("request_id"), str) else None
    try:
        if choice == "once":
            return int(approval.resolve_gateway_approval(session_key, "once", request_id=request_id) or 0) > 0
        return int(approval.resolve_gateway_approval(session_key, "deny", reason=reason or None, request_id=request_id) or 0) > 0
    except Exception:  # noqa: BLE001
        return False


def _own_choice(value: str, choices: Any) -> Optional[str]:
    """The choice [value] names, as Hermes holds it: it adds " (Recommended)" to the first one, which the notification never showed."""
    def bare(text: Any) -> str:
        return re.sub(r"\s*\(recommended\)\s*$", "", str(text), flags=re.IGNORECASE).strip()

    return next((c for c in choices or [] if c == value), None) or next((c for c in choices or [] if bare(c) == bare(value)), None)


def answer_here(entry: Dict[str, Any], value: str) -> bool:
    """Answers the question [entry] names from a notification's button. Strict: the session has one question waiting,
    it is the same question, and [value] is one of its own choices (never typed words); anything else is answered in
    the app. Through Hermes' own clarify queue (tools/clarify_gateway.py) when it waits in this process, else through
    the session itself (Hermes 1.0, as `_session_answer`). The idea comes from Redde (goosehouse-llc/redde)."""
    questions = entry.get("questions")
    if not isinstance(questions, list) or len(questions) != 1:
        return False
    asked = str((questions[0] or {}).get("question") or "").strip()
    return bool(asked) and (_queue_question(entry, asked, value) or _session_question(entry, asked, value))


def _queue_question(entry: Dict[str, Any], asked: str, value: str) -> bool:
    session_key = entry.get("session_key")
    if not isinstance(session_key, str) or not session_key:
        return False
    try:
        from tools import clarify_gateway
    except Exception:  # noqa: BLE001 - not a Hermes process (tests), or an older Hermes
        return False
    try:
        pending = clarify_gateway.get_pending_for_session(session_key, include_choice_prompts=True)
        if pending is None or pending.multi_select or str(pending.question or "").strip() != asked:
            return False
        choice = _own_choice(value, pending.choices)
        return choice is not None and bool(clarify_gateway.resolve_gateway_clarify(pending.clarify_id, choice))
    except Exception:  # noqa: BLE001
        return False


def _session_question(entry: Dict[str, Any], asked: str, value: str) -> bool:
    session_id = entry.get("session_id")
    if not isinstance(session_id, str) or not session_id:
        return False
    try:
        broker = importlib.import_module(f"{_PACKAGE}.pulse.work_broker").Broker(_profile_home(str(entry.get("profile") or "default")))
        pending = broker.questions(session_id)
        if len(pending) != 1 or pending[0].get("multi_select") or str(pending[0].get("question") or "").strip() != asked:
            return False
        choice = _own_choice(value, pending[0].get("choices"))
        return choice is not None and bool(broker.answer_question(pending[0], choice))
    except Exception as error:  # noqa: BLE001 - no session host here, or Hermes did not take it: answered in the app
        import logging

        logging.getLogger(__name__).info("pluk_notify: a question's session did not take its answer here (%s)", type(error).__name__)
        return False


@router.post("/answer")
async def post_answer(request: Request, response: Response) -> Dict[str, Any]:
    _no_store(response)
    _limited("answer")
    body = await _body(request)
    choice = body.get("choice")
    if choice not in ("deny", "once", "answer"):
        raise HTTPException(status_code=400, detail="choice is deny, once or answer")
    entry = await asyncio.to_thread(lambda: lib.store.Store().get_waiting(body.get("request_id")))
    if choice == "answer":
        value = body.get("value")
        if entry is None or entry.get("kind") != "question":
            return {"ok": True, "handled": False, "why": "gone"}
        if not isinstance(value, str) or not value or len(value) > 300:
            return {"ok": True, "handled": False, "why": "in_app"}
        handled = await asyncio.to_thread(answer_here, entry, value)
        return {"ok": True, "handled": bool(handled), "why": "" if handled else "in_app"}
    if entry is None or entry.get("kind") != "approval":
        return {"ok": True, "handled": False, "why": "gone"}
    if choice == "once":
        # Allowed only what the notification showed whole: the same command, short enough to be read there.
        shown = body.get("command")
        waiting = str(entry.get("command") or "")
        # {"read_whole": true}: the app's own card showed it whole, however long, and asked for the screen lock (0.13.3).
        # A command as long as what is kept (4000) may have been cut: it was not seen whole, so it is never allowed here.
        limit = 3999 if body.get("read_whole") is True else APPROVE_COMMAND_CHARS
        if not isinstance(shown, str) or not waiting or shown != waiting or len(waiting) > limit:
            return {"ok": True, "handled": False, "why": "in_app"}
    reason = lib.events.clean(body.get("reason"), 500)
    handled = await asyncio.to_thread(deny_here, entry, reason, choice)
    return {"ok": True, "handled": bool(handled), "why": "" if handled else "elsewhere"}

# ------------------------------------------------------------ the Matrix server's push gateway (matrix_push.py)


@router.get("/matrix/push")
async def get_matrix_push(response: Response) -> Dict[str, Any]:
    _no_store(response)
    return {"ready": bool(MATRIX_PUSH_READY) and lib.sealing.available(), "path": lib.matrix_push.GATEWAY_PATH}


@router.post("/matrix/notify")
async def post_matrix_notify(request: Request, response: Response) -> Dict[str, Any]:
    """The spec's push gateway call. Answers {rejected: [pushkeys]} with the pushkeys no paired phone has, so the
    Matrix server forgets those pushers; a call that is not a notification is answered empty."""
    _no_store(response)
    _limited("matrix")
    if not lib.matrix_push.key_ok(lib.store.data_dir(), lib.pairing.bearer(request)):
        raise HTTPException(status_code=401, detail="The gateway key is required")
    body = await _body(request)
    note = lib.matrix_push.parse(body)
    if note is None:
        return {"rejected": []}

    def send() -> list:
        store = lib.store.Store()
        known = store.devices()
        rejected = [key for key in note["devices"] if key not in known]
        now = time.time()
        for key in note["devices"]:
            if key in known:
                event = lib.matrix_push.event_of(note, now, lib.events.event_id("mx", note.get("event") or "", key, int(now * 1000)))
                lib.delivery.deliver(event, store=store, only_device=key)
        return rejected

    rejected = await asyncio.to_thread(send)
    return {"rejected": rejected}


# ------------------------------------------------------------ the agent that reads the allowed conversations
# matrix_agent.py (docs/PLAN_AGENT_CONVERSATIONS.md): the app links it, chooses the agent, allows conversations one
# by one; the agent's tools read only those, and every other tool is refused in the chat that read them.

def _agent_call(work):
    try:
        return work()
    except lib.matrix_agent.AgentError as error:
        raise HTTPException(status_code=error.status, detail=str(error)) from None


@router.get("/matrix/agent")
async def get_matrix_agent(response: Response) -> Dict[str, Any]:
    _no_store(response)
    _limited("read")
    return {"ok": True, **await asyncio.to_thread(lib.matrix_agent.state)}


@router.post("/matrix/agent/link")
async def post_matrix_agent_link(request: Request, response: Response) -> Dict[str, Any]:
    _no_store(response)
    _limited("pair")
    body = await _body(request)
    out = await asyncio.to_thread(lambda: _agent_call(lambda: lib.matrix_agent.link(
        body.get("homeserver"), body.get("user"), login_token=body.get("login_token"), password=body.get("password"))))
    body.clear()  # the password, if any, goes no further
    return {"ok": True, **out}


@router.post("/matrix/agent/unlink")
async def post_matrix_agent_unlink(response: Response) -> Dict[str, Any]:
    _no_store(response)
    _limited("answer")
    return {"ok": True, **await asyncio.to_thread(lib.matrix_agent.unlink)}


@router.post("/matrix/agent/settings")
async def post_matrix_agent_settings(request: Request, response: Response) -> Dict[str, Any]:
    _no_store(response)
    _limited("answer")
    body = await _body(request)
    return {"ok": True, **await asyncio.to_thread(lambda: _agent_call(lambda: lib.matrix_agent.set_settings(
        body.get("profile"), body.get("depth"), body.get("brief"),
        unanswered=body.get("unanswered"), wait_hours=body.get("wait_hours"))))}


@router.post("/matrix/agent/allow")
async def post_matrix_agent_allow(request: Request, response: Response) -> Dict[str, Any]:
    _no_store(response)
    _limited("answer")
    body = await _body(request)
    return {"ok": True, **await asyncio.to_thread(lambda: _agent_call(lambda: lib.matrix_agent.allow(
        body.get("room"), body.get("allowed"), body.get("name"), body.get("network"), body.get("depth"), body.get("automated"))))}


@router.post("/matrix/agent/revoke")
async def post_matrix_agent_revoke(response: Response) -> Dict[str, Any]:
    _no_store(response)
    _limited("answer")
    return {"ok": True, **await asyncio.to_thread(lib.matrix_agent.revoke_all)}


@router.get("/matrix/agent/drafts")
async def get_matrix_agent_drafts(response: Response, room: str = "") -> Dict[str, Any]:
    _no_store(response)
    _limited("read")
    return {"ok": True, "drafts": await asyncio.to_thread(lambda: lib.matrix_agent.drafts(room or None))}


@router.post("/matrix/agent/drafts/done")
async def post_matrix_agent_draft_done(request: Request, response: Response) -> Dict[str, Any]:
    _no_store(response)
    _limited("answer")
    body = await _body(request)
    ident = body.get("id")
    if not isinstance(ident, str) or not ident or len(ident) > 40:
        raise HTTPException(status_code=400, detail="id must be a draft's id")
    await asyncio.to_thread(lambda: lib.matrix_agent.drop_drafts(ident=ident))
    return {"ok": True}


@router.get("/matrix/agent/log")
async def get_matrix_agent_log(response: Response) -> Dict[str, Any]:
    _no_store(response)
    _limited("read")
    return {"ok": True, "items": await asyncio.to_thread(lib.matrix_agent.log)}


@router.post("/matrix/agent/log/clear")
async def post_matrix_agent_log_clear(response: Response) -> Dict[str, Any]:
    _no_store(response)
    _limited("answer")
    await asyncio.to_thread(lib.matrix_agent.clear_log)
    return {"ok": True}


@router.get("/matrix/agent/brief")
async def get_matrix_agent_brief(response: Response) -> Dict[str, Any]:
    _no_store(response)
    _limited("read")
    return {"ok": True, **await asyncio.to_thread(lambda: _agent_call(lib.matrix_agent.brief))}


@router.get("/matrix/agent/unanswered")
async def get_matrix_agent_unanswered(response: Response) -> Dict[str, Any]:
    _no_store(response)
    _limited("read")
    return {"ok": True, **await asyncio.to_thread(lambda: _agent_call(lib.matrix_agent.unanswered))}


@router.post("/matrix/agent/unanswered/done")
async def post_matrix_agent_unanswered_done(request: Request, response: Response) -> Dict[str, Any]:
    _no_store(response)
    _limited("answer")
    body = await _body(request)
    await asyncio.to_thread(lambda: _agent_call(lambda: lib.matrix_agent.let_go(body.get("room"), body.get("last"))))
    return {"ok": True}


@router.get("/matrix/agent/session")
async def get_matrix_agent_session(response: Response, session_id: str = "") -> Dict[str, Any]:
    """Whether this chat read messages: the app then treats it as incognito (deleted when left)."""
    _no_store(response)
    _limited("read")
    return {"ok": True, "messages": await asyncio.to_thread(lambda: lib.matrix_agent.is_messages_chat(session_id))}
