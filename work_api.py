"""Bot workstreams' Dashboard routes, under /api/plugins/pluk_notify (after Hermes Conduit's
dashboard/api/workstreams.py; MIT, (c) 2026 Hermes Conduit contributors). The apps' Work panel reads a bot's work and
acts on it, skipping the Bot Chat's model; its settings are the ones `hermes pluk-notify work` changes.

    GET  /workstreams?profile=&resolved=&before=   the bot's work: every open row with its status, checklist, last
                                                   result and the actions the user can take; counts for the strip
                                                   (working, needs_you, ready, waiting, questions); policy ("off" when
                                                   its workstreams are off). resolved=1: the Resolved list, a page at
                                                   a time (before: the last row's closed_at).
    GET  /workstreams/settings?profile=            policy, quick_steps, coordination, max_running, after_restart,
                                                   workstream_approvals, workstream_model, unavailable...
    POST /workstreams/settings?profile=            a change to any of them (a value out of range is a 400, changing
                                                   nothing); turning the policy on makes the bot's registry.
    GET  /workstreams/capacity?profile=            {capacity: {limit, most, held, free, working, waiting, needs_you,
                                                   ready}, on, findings}: how much more the bot can take now, by the
                                                   count that lets one start (work_way.py, after Conduit 0.350)
    GET  /workstreams/way?profile=                 {on, findings, most, max_running}: the bot's new way of working
                                                   (off by default) and Coordination: Automatic (findings off|automatic)
    POST /workstreams/way?profile=                 {on?: bool, findings?: "off"|"automatic"}: a wrong value is a 400,
                                                   changing nothing. GET /workstreams rows carry ``said`` ({state:
                                                   waiting|done, text, at}, what a workstream said of itself) and the
                                                   answer ``capacity`` and ``way``.
    POST /workstreams/{ref}/{action}?profile=      send {"text"}, stop, continue, check, approve or deny
                                                   {"request_id"}; pin, unpin, resolve, reopen; for a question (P1):
                                                   approve, decline, answer {"choice"}.

A refusal is a 4xx with ``code`` and ``detail``.

The bot directory (after Hermes Conduit's dashboard/api/directory.py; MIT, (c) 2026 Hermes Conduit contributors): what
each bot registered it has or knows, for the apps' "What it has" list. A discovery list only: nothing here gives any
bot a resource.

    GET  /directory/holds?profile=                 the bot's entries: title, summary, category, who sees it, how current
    POST /directory/holds/remove?profile=          {"id"}: the user removes one
    POST /directory/holds/visibility?profile=      {"id", "visibility", "bots"?}: the user widens or narrows who sees it
    GET  /directory/policy?profile=                who may discover each category
    POST /directory/policy?profile=                {"category", "level", "bots"?}
"""

from __future__ import annotations

import asyncio
import importlib
import json
import threading
import time
from typing import Any, Callable, Dict, Optional

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import JSONResponse

router = APIRouter()

MAX_BODY = 16 * 1024
LIMIT = 120
WINDOW_S = 60.0
NO_STORE = {"Cache-Control": "no-store"}
# A refusal's code -> its HTTP status (Conduit's).
REFUSAL_STATUS = {"no_such_work": 404, "missing": 400, "unknown_action": 404, "off": 409, "busy": 409,
                  "not_now": 409, "starting": 409, "still_running": 409, "too_long": 413, "open_elsewhere": 409,
                  "mid_turn": 409, "maybe_sent": 409, "unavailable": 503, "hermes": 502, "invalid": 400, "taken": 409,
                  "unknown_choice": 400}
# Reads and actions count apart, so reading often never holds up a Stop.
_hits: dict[str, list[float]] = {"read": [], "act": []}
_hits_lock = threading.Lock()


def _limited(kind: str) -> None:
    now = time.monotonic()
    with _hits_lock:
        hits = _hits[kind]
        hits[:] = [t for t in hits if now - t < WINDOW_S]
        if len(hits) >= LIMIT:
            raise HTTPException(status_code=429, detail="Too many work requests; try again shortly", headers=NO_STORE)
        hits.append(now)


def _module(name: str) -> Any:
    return importlib.import_module(f"{__package__}.pulse.{name}")


def _profile(value: Any) -> str:
    events = importlib.import_module(f"{__package__}.events")
    if value in (None, ""):
        return "default"
    # A name Hermes would not take is refused, never read as the default profile's
    if events.profile_name(value) != value:
        raise HTTPException(status_code=400, detail="Unknown profile", headers=NO_STORE)
    return value


def _profile_home(profile: str) -> Any:
    try:
        from hermes_cli.profiles import get_profile_dir

        return get_profile_dir(profile)
    except Exception:  # noqa: BLE001 - an older Hermes, or tests
        store = importlib.import_module(f"{__package__}.store")
        root = store.hermes_root()
        return root if profile == "default" else root / "profiles" / profile.lower()


def _scoped(profile: str, action: Callable[[Any, Any], Dict[str, Any]]) -> Dict[str, Any]:
    """Runs ``action(work_tool, home)`` in the bot's profile scope, through the copy of work_tool Hermes loaded for
    that bot (its hooks see the bot's turns), else this process's own."""
    tool = _module("work_tool")
    setup = _module("room_setup")
    home = _profile_home(profile)
    way = importlib.import_module(f"{__package__}.work_way")
    with setup.profile_scope(profile):
        chosen = tool.copy_for(home) or tool
        way.raise_limit(chosen.work_store)  # up to 12 at once, in this process too
        return action(chosen, home)


async def _route(kind: str, profile: str, action: Callable[[Any, Any], Dict[str, Any]]) -> Any:
    _limited(kind)
    try:
        answer = await asyncio.to_thread(_scoped, profile, action)
    except HTTPException as exc:
        exc.headers = {**(exc.headers or {}), **NO_STORE}
        raise
    except ImportError as exc:
        raise HTTPException(status_code=501, detail=f"This Hermes lacks what bot workstreams need: {exc}",
                            headers=NO_STORE) from None
    if answer.get("ok") is False:
        code = str(answer.get("error") or "refused")
        return JSONResponse({"detail": answer.get("note") or code, "code": code,
                             **({"work": answer["work"]} if "work" in answer else {})},
                            status_code=REFUSAL_STATUS.get(code, 409), headers=NO_STORE)
    return {**answer, "ok": True}


async def _body(request: Request) -> Dict[str, Any]:
    raw = await request.body()
    if len(raw) > MAX_BODY:
        raise HTTPException(status_code=413, detail="Body too large", headers=NO_STORE)
    try:
        value = json.loads(raw.decode("utf-8")) if raw else {}
    except (ValueError, UnicodeDecodeError):
        raise HTTPException(status_code=400, detail="Body is not JSON", headers=NO_STORE) from None
    if not isinstance(value, dict):
        raise HTTPException(status_code=400, detail="Expected a JSON object", headers=NO_STORE)
    return value


@router.get("/workstreams")
async def get_workstreams(response: Response, profile: Optional[str] = None, resolved: bool = False,
                          before: Optional[float] = None) -> Any:
    response.headers["Cache-Control"] = "no-store"
    name = _profile(profile)
    if resolved:
        return await _route("read", name, lambda tool, home: tool.app_list(home, resolved=True, before=before))
    return await _route("read", name, lambda tool, home: _with_way(tool, home, tool.app_list(home)))


def _way() -> Any:
    return importlib.import_module(f"{__package__}.work_way")


def _with_way(tool: Any, home: Any, answer: Dict[str, Any]) -> Dict[str, Any]:
    """The Work panel's list with what each workstream said of itself, the bot's capacity and its way of working."""
    way = _way()
    answer["way"] = way.settings(home)
    if not tool.work_store.exists(home) or answer.get("ok") is False:
        return answer
    try:
        store = tool.work_store.Store(home)
        answer["capacity"] = way.capacity(store)
        for row in answer.get("work") or []:
            work = store.get(row.get("ref")) if isinstance(row, dict) else None
            marked = way.said(store, work) if work is not None else None
            if marked:
                row["said"] = marked
    except Exception:  # noqa: BLE001 - the list itself still answers
        pass
    return answer


def _capacity(tool: Any, home: Any) -> Dict[str, Any]:
    way = _way()
    settings = way.settings(home)
    if not tool.work_store.exists(home):
        limit = tool.work_store.DEFAULT_MAX_RUNNING
        count = {"limit": limit, "most": way.LIMIT, "held": 0, "free": limit, "working": 0, "waiting": 0,
                 "needs_you": 0, "ready": 0}
    else:
        count = way.capacity(tool.work_store.Store(home))
    return {"capacity": count, **settings}


def _way_settings(tool: Any, home: Any) -> Dict[str, Any]:
    way = _way()
    store = tool.work_store.Store(home) if tool.work_store.exists(home) else None
    return {**way.settings(home), "most": way.LIMIT,
            "max_running": store.max_running() if store is not None else tool.work_store.DEFAULT_MAX_RUNNING}


def _followed(name: str, answer: Dict[str, Any]) -> Dict[str, Any]:
    """With whether this bot follows its missions by itself (missions.py): on for every bot until turned off here."""
    from .store import Store

    return {**answer, "follow": (name or "default") not in Store().settings()["follow_off"]}


def _set_follow(name: str, on: Any) -> None:
    from .store import Store

    if not isinstance(on, bool):
        raise HTTPException(status_code=400, detail="`follow` must be true or false", headers=NO_STORE)
    store, name = Store(), name or "default"
    off = set(store.settings()["follow_off"]) - {name}
    store.set_follow_off(sorted(off if on else off | {name}))


def _save_way(tool: Any, home: Any, body: Dict[str, Any]) -> Dict[str, Any]:
    way = _way()
    if not body:
        return _way_settings(tool, home)
    try:
        way.save(home, body)
    except way.WayError as exc:
        return _refused("invalid", str(exc))
    return _way_settings(tool, home)


@router.get("/workstreams/capacity")
async def get_workstreams_capacity(response: Response, profile: Optional[str] = None) -> Any:
    response.headers["Cache-Control"] = "no-store"
    name = _profile(profile)
    return await _route("read", name, lambda tool, home: _followed(name, _capacity(tool, home)))


@router.get("/workstreams/way")
async def get_workstreams_way(response: Response, profile: Optional[str] = None) -> Any:
    response.headers["Cache-Control"] = "no-store"
    name = _profile(profile)
    return await _route("read", name, lambda tool, home: _followed(name, _way_settings(tool, home)))


@router.post("/workstreams/way")
async def post_workstreams_way(request: Request, response: Response, profile: Optional[str] = None) -> Any:
    response.headers["Cache-Control"] = "no-store"
    name = _profile(profile)
    body = await _body(request)
    if "follow" in body:
        await asyncio.to_thread(_set_follow, name, body.pop("follow"))
    return await _route("act", name, lambda tool, home: _followed(name, _save_way(tool, home, body)))


@router.get("/workstreams/settings")
async def get_workstreams_settings(response: Response, profile: Optional[str] = None) -> Any:
    response.headers["Cache-Control"] = "no-store"
    return await _route("read", _profile(profile), lambda tool, home: tool.app_settings(home))


@router.post("/workstreams/settings")
async def post_workstreams_settings(request: Request, response: Response, profile: Optional[str] = None) -> Any:
    response.headers["Cache-Control"] = "no-store"
    name = _profile(profile)
    body = await _body(request)
    return await _route("act", name, lambda tool, home: tool.app_set_settings(home, body))


@router.post("/workstreams/{ref}/{action}")
async def post_workstream_action(ref: str, action: str, request: Request, response: Response,
                                 profile: Optional[str] = None) -> Any:
    response.headers["Cache-Control"] = "no-store"
    name = _profile(profile)
    body = await _body(request)
    return await _route("act", name, lambda tool, home: tool.app_act(home, ref, action, body))


# The bot directory: what each bot has or knows (pulse/directory_store.py, pulse/directory_tool.py)


def _ago(when: float) -> str:
    seconds = max(0, int(time.time() - float(when or 0)))
    if seconds < 3600:
        return "just now" if seconds < 60 else f"{seconds // 60} min ago"
    if seconds < 86400:
        return f"{seconds // 3600} h ago"
    return f"{seconds // 86400} d ago"


def _directory_here(tool: Any, home: Any) -> tuple:
    store = _module("directory_store")
    here = tool._here(home)
    here.ago = _ago
    return _module("directory_tool"), store, here


def _hold_row(dtool: Any, store: Any, here: Any, directory: Any, entry: Dict[str, Any], policy: Dict[str, Any]) -> Dict[str, Any]:
    level, bots = directory.visibility(entry, policy)
    return {"id": entry["id"], "title": entry["title"], "summary": entry["summary"], "relation": entry["relation"],
            "category": entry["category"], "category_name": store.CATEGORY_NAMES.get(entry["category"], ""),
            "sensitive": entry["sensitive"], "aliases": entry["aliases"], "via": entry["via"],
            "visibility": {"level": level, "bots": sorted(bots), "own": entry["visibility"],
                           "set_by": entry["visibility_by"]},
            "confirmed_at": entry["confirmed_at"], "needs_confirmation": store.needs_confirmation(entry),
            "flag": entry["flag"] or None, "created_at": entry["created_at"], "updated_at": entry["updated_at"],
            "state": dtool._state(here, entry)}


def _bots_of(here: Any) -> list:
    return [{"profile": here.me, "name": here.name}] + [{"profile": profile, "name": name}
                                                         for profile, _, name in here.bots]


def _holds(tool: Any, home: Any) -> Dict[str, Any]:
    dtool, store, here = _directory_here(tool, home)
    directory = here.directory
    policy = directory.policy()
    return {"bot": {"profile": here.me, "name": here.name}, "limit": store.MAX_LIVE,
            "entries": [_hold_row(dtool, store, here, directory, entry, policy) for entry in directory.owned(here.me)],
            "levels": list(store.LEVELS), "bots": _bots_of(here)}


def _refused(code: str, note: str) -> Dict[str, Any]:
    return {"ok": False, "error": code, "note": note}


def _remove_hold(tool: Any, home: Any, body: Dict[str, Any]) -> Dict[str, Any]:
    _, store, here = _directory_here(tool, home)
    entry_id = body.get("id")
    if not isinstance(entry_id, str) or not entry_id:
        return _refused("missing", "id is required")
    directory = here.directory
    entry = directory.get(entry_id)
    if entry is None or entry["owner"] != here.me:
        return _refused("no_such_work", "This bot has no such entry")
    try:
        directory.remove(None, entry_id)
    except store.DirectoryError as exc:
        return _refused("no_such_work", str(exc))
    directory.count("user_removed")
    return {"removed": entry_id}


def _hold_visibility(tool: Any, home: Any, body: Dict[str, Any]) -> Dict[str, Any]:
    dtool, store, here = _directory_here(tool, home)
    if not isinstance(body.get("id"), str):
        return _refused("missing", "id and visibility are required")
    directory = here.directory
    entry = directory.get(body["id"])
    if entry is None or entry["owner"] != here.me or entry["deleted"]:
        return _refused("no_such_work", "This bot has no such entry")
    bots = body.get("bots") or []
    if not isinstance(bots, list):
        return _refused("invalid", "bots is a list of profiles")
    try:
        changed = directory.update(None, body["id"], {"visibility": body.get("visibility"), "bots": bots}, by="user")
    except store.DirectoryError as exc:
        return _refused("invalid", str(exc))
    return {"entry": _hold_row(dtool, store, here, directory, changed, directory.policy())}


def _policy(tool: Any, home: Any) -> Dict[str, Any]:
    _, store, here = _directory_here(tool, home)
    policy = here.directory.policy()
    return {"categories": [policy[category] for category in store.CATEGORIES], "levels": list(store.LEVELS),
            "bots": _bots_of(here)}


def _save_policy(tool: Any, home: Any, body: Dict[str, Any]) -> Dict[str, Any]:
    _, store, here = _directory_here(tool, home)
    bots = body.get("bots") or []
    if not isinstance(bots, list):
        return _refused("invalid", "bots is a list of profiles")
    try:
        return {"category": here.directory.set_policy(str(body.get("category") or ""), str(body.get("level") or ""),
                                                      [str(bot) for bot in bots])}
    except store.DirectoryError as exc:
        return _refused("invalid", str(exc))


@router.get("/directory/holds")
async def get_directory_holds(response: Response, profile: Optional[str] = None) -> Any:
    response.headers["Cache-Control"] = "no-store"
    return await _route("read", _profile(profile), _holds)


@router.post("/directory/holds/remove")
async def post_directory_holds_remove(request: Request, response: Response, profile: Optional[str] = None) -> Any:
    response.headers["Cache-Control"] = "no-store"
    name = _profile(profile)
    body = await _body(request)
    return await _route("act", name, lambda tool, home: _remove_hold(tool, home, body))


@router.post("/directory/holds/visibility")
async def post_directory_holds_visibility(request: Request, response: Response, profile: Optional[str] = None) -> Any:
    response.headers["Cache-Control"] = "no-store"
    name = _profile(profile)
    body = await _body(request)
    return await _route("act", name, lambda tool, home: _hold_visibility(tool, home, body))


@router.get("/directory/policy")
async def get_directory_policy(response: Response, profile: Optional[str] = None) -> Any:
    response.headers["Cache-Control"] = "no-store"
    return await _route("read", _profile(profile), _policy)


@router.post("/directory/policy")
async def post_directory_policy(request: Request, response: Response, profile: Optional[str] = None) -> Any:
    response.headers["Cache-Control"] = "no-store"
    name = _profile(profile)
    body = await _body(request)
    return await _route("act", name, lambda tool, home: _save_policy(tool, home, body))
