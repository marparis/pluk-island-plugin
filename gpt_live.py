"""GPT-Live (OpenAI's live voice) for the app's Call menu: the app's WebRTC offer goes here, this host starts the call
at OpenAI and returns OpenAI's answer. Nothing that pays for the call ever leaves this host.

Two ways to pay, never one standing in for the other:

    subscription  the ChatGPT plan Hermes is signed in to (`hermes auth`, OpenAI Codex): the default. It goes through
                  ChatGPT's own Codex address, which OpenAI does not document and may change.
    api           this host's OpenAI key, billed by the minute: only when the Hermes config says
                  voice.gpt_live.conduit_api_billing: true (or pluk_api_billing: true), at most
                  voice.gpt_live.conduit_api_daily_calls calls a day (20 unless set).

The app asks voice/modes which one this host can do and names it in its request; a call on one path that fails is an
error, never a call on the other. Taken from hermes-conduit-notifier's dashboard/api/gpt_live.py (MIT, (c) 2026
Hermes Conduit contributors; see LICENSE-CONDUIT), reduced to what the app sends: the offer, a briefing and the path.
"""

from __future__ import annotations

import http.client
import json
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, Dict, List, Optional, Tuple

from . import gemini

GPT_LIVE_URL = "https://chatgpt.com/backend-api/codex/realtime/calls?intent=quicksilver&architecture=avas"
# ChatGPT moves accounts to this GA address one at a time; a moved account's refusal of the one above names it.
GPT_LIVE_GA_URL = "https://chatgpt.com/backend-api/codex/live/sessions"
GA_REFUSAL = "/backend-api/codex/live/sessions"
DEFAULT_MODEL = "gpt-live-1-codex"
DEFAULT_VOICE = "cove"
API_BASE_URL = "https://api.openai.com/v1"
API_HOST = "api.openai.com"
API_DEFAULT_MODEL = "gpt-live-1"
API_DEFAULT_VOICE = "marin"
API_SWITCHES = ("pluk_api_billing", "conduit_api_billing")
API_DAILY_KEYS = ("pluk_api_daily_calls", "conduit_api_daily_calls")
API_DAILY_CALLS = 20
DAY_S = 24 * 60 * 60
TIMEOUT_S = 30.0
MAX_ANSWER_BYTES = 64 * 1024
MAX_ERROR_BYTES = 4096
MAX_BRIEFING_CHARS = 32 * 1024
CALL_LIMIT = 10
CALL_WINDOW_S = 60.0
# Codex allows a session's seeded items about 8,192 estimated tokens; a margin keeps us under.
ITEMS_BUDGET_TOKENS = 8192 - 512
NO_FALLBACK = "No API key was used."
NO_SUBSCRIPTION = "The ChatGPT subscription was not used."
WAIT_FOR_USER = (
    "Opening policy: do not speak first. When the call starts, stay silent until the user "
    "speaks, then answer what they said."
)
_CALL_ID = re.compile(r"rtc_[A-Za-z0-9_-]+|[0-9a-fA-F-]{36}")
_VOICE = re.compile(r"[a-z][a-z0-9_-]{0,31}")

GetEnv = Callable[[str], Optional[str]]
Post = Callable[[str, Dict[str, str], Dict[str, Any]], Tuple[int, str, str]]


class _Answered(gemini.TokenError):
    """OpenAI said yes and then something failed: a session may have started (and an API one is billed)."""


# ---------------------------------------------------------------- settings and credentials

def settings() -> Dict[str, Any]:
    """The Hermes config's voice.gpt_live block, or {}."""
    try:
        from hermes_cli.config import load_config
        config = load_config()
    except Exception:  # noqa: BLE001 - no Hermes, or a config it can't read: nothing set
        return {}
    voice = config.get("voice") if isinstance(config, dict) else None
    live = voice.get("gpt_live") if isinstance(voice, dict) else None
    return live if isinstance(live, dict) else {}


def codex_credentials(read_only: bool = False) -> Tuple[str, str]:
    """(bearer, ChatGPT account id) from Hermes' Codex sign-in; TokenError(503) when there is none."""
    try:
        from hermes_cli.auth_codex import resolve_codex_runtime_credentials
        from hermes_cli.auth_constants import _decode_jwt_claims
    except ImportError:
        raise gemini.TokenError(503, "This Hermes has no ChatGPT (Codex) sign-in. " + NO_FALLBACK) from None
    try:
        try:
            credentials = resolve_codex_runtime_credentials(refresh_if_expiring=not read_only, read_only=read_only)
        except TypeError:  # a Hermes before read_only
            credentials = resolve_codex_runtime_credentials(refresh_if_expiring=not read_only)
    except Exception:  # noqa: BLE001 - its text could carry account details
        raise gemini.TokenError(503, "GPT-Live needs a ChatGPT sign-in on the Hermes host: run `hermes auth` and "
                                "choose OpenAI Codex. " + NO_FALLBACK) from None
    token = str(credentials.get("api_key") or "").strip() if isinstance(credentials, dict) else ""
    try:
        claims = _decode_jwt_claims(token)
    except Exception:  # noqa: BLE001
        claims = None
    claims = claims.get("https://api.openai.com/auth") if isinstance(claims, dict) else None
    account = claims.get("chatgpt_account_id") if isinstance(claims, dict) else None
    if not token or not isinstance(account, str) or not account.strip() or any(c in token + account for c in "\r\n"):
        raise gemini.TokenError(503, "GPT-Live needs a ChatGPT sign-in with a ChatGPT account. " + NO_FALLBACK)
    return token, account.strip()


def _first(live: Dict[str, Any], names: Tuple[str, ...]) -> Any:
    return next((live[n] for n in names if n in live), None)


def api_enabled(live: Dict[str, Any]) -> bool:
    return _first(live, API_SWITCHES) is True  # only a real true: "yes" or 1 never turns billing on


def api_daily_calls(live: Dict[str, Any]) -> int:
    value = _first(live, API_DAILY_KEYS)
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else API_DAILY_CALLS


def api_credentials(live: Dict[str, Any], get_env: GetEnv) -> Tuple[str, str]:
    """(key, base URL) for the API path. The host's own OpenAI key only ever goes to OpenAI."""
    base_url = str(live.get("base_url") or API_BASE_URL).strip().rstrip("/")
    parsed = urllib.parse.urlparse(base_url)
    if parsed.scheme != "https" or not parsed.hostname or parsed.query or parsed.fragment or any(c in base_url for c in "\r\n\t "):
        raise gemini.TokenError(503, "voice.gpt_live.base_url must be an https address. " + NO_SUBSCRIPTION)
    key = str(live.get("api_key") or "").strip()
    if not key:
        if parsed.hostname != API_HOST or parsed.port not in (None, 443):
            raise gemini.TokenError(503, "voice.gpt_live.base_url is not OpenAI, so it needs its own voice.gpt_live.api_key. "
                                    + NO_SUBSCRIPTION)
        key = str(get_env("VOICE_TOOLS_OPENAI_KEY") or get_env("OPENAI_API_KEY") or "").strip()
    if not key or any(c in key for c in "\r\n"):
        raise gemini.TokenError(503, "GPT-Live on an API key needs OPENAI_API_KEY on the Hermes host. " + NO_SUBSCRIPTION)
    return key, base_url


# ---------------------------------------------------------------- what the Call menu shows

def status(live: Optional[Dict[str, Any]] = None, codex: Optional[Callable[..., Tuple[str, str]]] = None,
           get_env: Optional[GetEnv] = None) -> Dict[str, Any]:
    """Whether this host can start GPT-Live, and on which path: the subscription when signed in, else the API key
    when the config allows it. Never a key."""
    live = settings() if live is None else live
    try:
        (codex or codex_credentials)(read_only=True)
        return {"available": True, "billing": "subscription"}
    except gemini.TokenError:
        pass
    if api_enabled(live) and api_daily_calls(live) > 0:
        try:
            api_credentials(live, get_env or gemini._env_value)
            return {"available": True, "billing": "api"}
        except gemini.TokenError:
            return {"available": False, "reason": "no_api_key"}
    return {"available": False, "reason": "no_sign_in"}


# ---------------------------------------------------------------- starting a call

class _Limiter:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._hits: Dict[str, List[float]] = {}

    def take(self, key: str, limit: int, window: float, now: float, message: str) -> float:
        with self._lock:
            kept = [t for t in self._hits.get(key, []) if now - t < window]
            if len(kept) >= limit:
                raise gemini.TokenError(429, message)
            kept.append(now)
            self._hits[key] = kept
            return now

    def give_back(self, key: str, stamp: float) -> None:
        with self._lock:
            hits = self._hits.get(key, [])
            if stamp in hits:
                hits.remove(stamp)


_calls = _Limiter()
_api_days = _Limiter()


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:  # the bearer must not follow a redirect
        return None


_opener = urllib.request.build_opener(_NoRedirect)


def _post(url: str, headers: Dict[str, str], body: Dict[str, Any]) -> Tuple[int, str, str]:
    """POST the offer; (status, answer, Location). A refusal's body is read only to find the GA sentence."""
    request = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"), method="POST",
                                     headers={**headers, "Content-Type": "application/json"})
    answered = False
    try:
        with _opener.open(request, timeout=TIMEOUT_S) as response:
            answered = 200 <= response.status < 300
            answer = response.read(MAX_ANSWER_BYTES + 1)
            if len(answer) > MAX_ANSWER_BYTES:
                raise _Answered(502, "GPT-Live returned an invalid answer.")
            return response.status, answer.decode("utf-8", "replace"), response.headers.get("Location", "")
    except urllib.error.HTTPError as exc:
        try:
            detail = exc.read(MAX_ERROR_BYTES).decode("utf-8", "replace")
        except Exception:  # noqa: BLE001
            detail = ""
        exc.close()
        return exc.code, detail, ""
    except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException, ValueError):
        raise (_Answered if answered else gemini.TokenError)(502, "GPT-Live could not reach OpenAI.") from None


def _clean(body: Dict[str, Any]) -> Tuple[str, str, Optional[str], Optional[str]]:
    sdp = body.get("sdp")
    if not isinstance(sdp, str) or not sdp.startswith("v=0") or len(sdp) > 64 * 1024:
        raise gemini.TokenError(400, "sdp must be a WebRTC offer")
    billing = body.get("billing", "subscription")
    if billing not in ("subscription", "api"):
        raise gemini.TokenError(400, "billing must be subscription or api")
    briefing = body.get("briefing")
    if briefing is not None and (not isinstance(briefing, str) or len(briefing) > MAX_BRIEFING_CHARS):
        raise gemini.TokenError(400, "briefing must be text of at most 32 KB")
    voice = body.get("voice")
    if voice is not None:
        voice = str(voice).strip().lower() if isinstance(voice, str) else ""
        if not _VOICE.fullmatch(voice):
            raise gemini.TokenError(400, "voice must be a voice name such as cove")
    return sdp, billing, (briefing or "").strip() or None, voice


def _instructions(live: Dict[str, Any], briefing: Optional[str]) -> str:
    parts = [str(live.get("instructions") or "").strip(), briefing or "", WAIT_FOR_USER]
    return "\n\n".join(p for p in parts if p)


def _estimated_tokens(items: list) -> int:
    return -(-len(json.dumps(items).encode("ascii")) // 4)


def _answer_of(text: str, location: str) -> Tuple[Optional[str], Optional[str]]:
    """(SDP, session id) from an answer: the SDP itself with the call in Location, or GA's JSON."""
    if text.startswith("v=0"):
        return text, urllib.parse.urlparse(location).path.rstrip("/").rsplit("/", 1)[-1]
    try:
        answer = json.loads(text)
    except ValueError:
        return None, None
    session = answer.get("session") if isinstance(answer, dict) else None
    transport = answer.get("transport") if isinstance(answer, dict) else None
    return (transport.get("sdp") if isinstance(transport, dict) else None,
            session.get("id") if isinstance(session, dict) else None)


def _good(sdp: Any, session_id: Any) -> bool:
    return (isinstance(sdp, str) and sdp.startswith("v=0") and isinstance(session_id, str)
            and 0 < len(session_id) <= 256 and session_id.isprintable())


def _subscription(sdp: str, briefing: Optional[str], voice: Optional[str], live: Dict[str, Any],
                  codex: Callable[..., Tuple[str, str]], post: Post) -> Dict[str, Any]:
    token, account = codex()
    headers = {"Authorization": f"Bearer {token}", "ChatGPT-Account-Id": account, "OpenAI-Alpha": "quicksilver=v2"}
    model = str(live.get("subscription_model") or "").strip() or DEFAULT_MODEL
    voice = voice or str(live.get("subscription_voice") or "").strip() or DEFAULT_VOICE
    session: Dict[str, Any] = {"model": model, "instructions": _instructions(live, briefing),
                               "audio": {"output": {"voice": voice}}, "delegation": {"type": "client"}}
    # This model doesn't read the instructions: the briefing goes as a developer item, when it fits Codex's budget.
    items = [{"type": "message", "role": "developer", "content": [{"type": "input_text", "text": briefing}]}] if briefing else []
    seeded = bool(items) and _estimated_tokens(items) <= ITEMS_BUDGET_TOKENS
    status, text, location = post(GPT_LIVE_URL, headers, {"sdp": sdp, "session": {**session, **({"initial_items": items} if seeded else {})}})
    if 400 <= status < 500 and GA_REFUSAL in text:
        # An account on the GA address: it drops the request's instructions, so the app sends the briefing after the start.
        status, text, location = post(GPT_LIVE_GA_URL, headers, {"session": session, "transport": {"type": "webrtc", "sdp": sdp}})
        if not 200 <= status < 300:
            raise gemini.TokenError(502, f"GPT-Live was refused (HTTP {status}): check the ChatGPT sign-in and its voice access. " + NO_FALLBACK)
        answer, session_id = _answer_of(text, location)
        if not _good(answer, session_id):
            raise _Answered(502, "GPT-Live returned an invalid answer. " + NO_FALLBACK)
        return {"auth": "subscription", "events": "ga", "session": {"id": session_id}, "transport": {"type": "webrtc", "sdp": answer},
                "voice": voice, "briefing_applied": False}
    if not 200 <= status < 300:
        raise gemini.TokenError(502, f"GPT-Live was refused (HTTP {status}): check the ChatGPT sign-in and its voice access. " + NO_FALLBACK)
    answer, session_id = _answer_of(text, location)
    if not _good(answer, session_id) or not _CALL_ID.fullmatch(str(session_id)):
        raise _Answered(502, "GPT-Live returned an invalid answer. " + NO_FALLBACK)
    return {"auth": "subscription", "events": "frameless", "session": {"id": session_id}, "transport": {"type": "webrtc", "sdp": answer},
            "voice": voice, "briefing_applied": seeded}


def _api(sdp: str, briefing: Optional[str], voice: Optional[str], live: Dict[str, Any], get_env: GetEnv, post: Post,
         now: float) -> Dict[str, Any]:
    if not api_enabled(live):
        raise gemini.TokenError(403, "GPT-Live on the API key is off: set voice.gpt_live.pluk_api_billing: true in the "
                                "Hermes config to allow it. " + NO_SUBSCRIPTION)
    daily = api_daily_calls(live)
    if daily == 0:
        raise gemini.TokenError(403, "GPT-Live on the API key allows no calls a day. " + NO_SUBSCRIPTION)
    key, base_url = api_credentials(live, get_env)
    stamp = _api_days.take("api", daily, DAY_S, now, "Today's GPT-Live calls on the API key are used up. Nothing was billed.")
    model = str(live.get("model") or "").strip() or API_DEFAULT_MODEL
    voice = voice or str(live.get("voice") or "").strip() or API_DEFAULT_VOICE
    session = {"model": model, "instructions": _instructions(live, briefing), "audio": {"output": {"voice": voice}},
               "delegation": {"type": "client"}}
    try:
        status, text, _location = post(f"{base_url}/live/sessions", {"Authorization": f"Bearer {key}"},
                                       {"session": session, "transport": {"type": "webrtc", "sdp": sdp}})
        if not 200 <= status < 300:
            reason = {401: "OpenAI refused the API key", 429: "OpenAI is out of quota for this key"}.get(status, f"GPT-Live was refused (HTTP {status})")
            raise gemini.TokenError(429 if status == 429 else 502, f"{reason}. " + NO_SUBSCRIPTION)
        answer, session_id = _answer_of(text, "")
        if not _good(answer, session_id):
            raise _Answered(502, "GPT-Live returned an invalid answer. " + NO_SUBSCRIPTION)
    except _Answered:
        raise  # a session may be billed: the day's call stays counted
    except BaseException:
        _api_days.give_back("api", stamp)
        raise
    return {"auth": "api", "events": "ga", "session": {"id": session_id}, "transport": {"type": "webrtc", "sdp": answer},
            "voice": voice, "briefing_applied": bool(briefing)}


def create_session(body: Dict[str, Any], *, live: Optional[Dict[str, Any]] = None,
                   codex: Optional[Callable[..., Tuple[str, str]]] = None, get_env: Optional[GetEnv] = None,
                   post: Optional[Post] = None, clock: Callable[[], float] = time.monotonic) -> Dict[str, Any]:
    """Starts one call on the path the app named; OpenAI's answer, and whether the briefing is in the session."""
    sdp, billing, briefing, voice = _clean(body)
    now = clock()
    _calls.take("calls", CALL_LIMIT, CALL_WINDOW_S, now, "Too many GPT-Live calls were started; try again in a minute")
    live = settings() if live is None else live
    if billing == "api":
        return _api(sdp, briefing, voice, live, get_env or gemini._env_value, post or _post, now)
    return _subscription(sdp, briefing, voice, live, codex or codex_credentials, post or _post)
