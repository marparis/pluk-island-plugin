"""Grok Live (xAI's realtime voice) for the app's Call menu: a relay on the Dashboard's own address.

The app opens a WebSocket here (`voice/grok-socket`, behind the Dashboard's WebSocket sign-in) and this host opens one
to wss://api.x.ai/v1/realtime, adding only the Authorization header on the way. The app owns the conversation
(session.update, audio, function calls); the relay never reads or rewrites it. Nothing that pays for the call ever
leaves this host.

What pays, in Hermes' own order, and the first answer is final:

    subscription  the SuperGrok sign-in (`hermes auth add xai-oauth`)
    api           this host's XAI_API_KEY, when there is no SuperGrok sign-in

A sign-in that fails to refresh is an error, never a quiet switch to the billed key. Taken from
hermes-conduit-notifier's dashboard/api/grok_live.py (MIT, (c) 2026 Hermes Conduit contributors; see LICENSE-CONDUIT),
reduced to one profile and the app's needs. The settings may sit under voice.grok_live in the Hermes config (model,
voice), as Conduit's do.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import re
import threading
import time
import urllib.parse
from typing import Any, Callable, Dict, Optional, Tuple

from . import gemini

GROK_LIVE_URL = "wss://api.x.ai/v1/realtime"
DEFAULT_MODEL = "grok-voice-latest"
DEFAULT_VOICE = "eve"
CONNECT_TIMEOUT_S = 15.0
# The app sends audio throughout the call: a quiet client's relay is released.
IDLE_S = 60.0
# A call connects once (plus a reconnect or two): a looping client is stopped.
LIMIT = 10
WINDOW_S = 60.0
MAX_OPEN = 3
# The app's frames are short audio chunks and one session.update with the briefing; xAI's carry the model's audio.
MAX_CLIENT_FRAME_BYTES = 256 * 1024
MAX_SERVER_FRAME_BYTES = 16 * 1024 * 1024
_CLOSE_REASON_MAX_BYTES = 120
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")

# Close codes the app reads. 4xxx won't change on a retry, except 4502 (xAI unreachable or gone mid-call).
CLOSE_NO_CREDENTIAL = 4503
CLOSE_UNAUTHORIZED = 4401
CLOSE_RATE_LIMITED = 4429
CLOSE_REFUSED = 4400
CLOSE_UNREACHABLE = 4502
CLOSE_FAILED = 4500

NO_CREDENTIAL = "Grok Live needs xAI on the Hermes host: sign in with SuperGrok (`hermes auth add xai-oauth`) or set XAI_API_KEY."
SIGN_IN_FAILED = "The Hermes host couldn't read its xAI sign-in; try again, or sign in again with `hermes auth add xai-oauth`."

GetEnv = Callable[[str], Optional[str]]


def settings() -> Dict[str, Any]:
    """The config's voice.grok_live block, or {}."""
    try:
        from hermes_cli.config import load_config
        config = load_config()
    except Exception:  # noqa: BLE001
        return {}
    voice = config.get("voice") if isinstance(config, dict) else None
    live = voice.get("grok_live") if isinstance(voice, dict) else None
    return live if isinstance(live, dict) else {}


def _name(value: Any, fallback: str) -> str:
    text = str(value or "").strip()
    return text if _NAME.fullmatch(text) else fallback


def model_voice(live: Optional[Dict[str, Any]] = None, get_env: Optional[GetEnv] = None) -> Tuple[str, str]:
    live = settings() if live is None else live
    get_env = get_env or gemini._env_value
    env_model = get_env("PLUK_GROK_LIVE_MODEL") or get_env("CONDUIT_GROK_LIVE_MODEL")
    return _name(env_model or live.get("model"), DEFAULT_MODEL), _name(live.get("voice"), DEFAULT_VOICE)


def _absent(exc: ImportError, *names: str) -> None:
    """Only a Hermes without the module falls back; a broken import inside it is a failed sign-in."""
    if exc.name not in names:
        raise gemini.TokenError(503, SIGN_IN_FAILED)


def _resolver() -> Optional[Callable[[], Any]]:
    """Hermes' xAI sign-in resolver (hermes_cli/auth_xai.py, tools/xai_http.py before), else None."""
    try:
        from hermes_cli.auth_xai import resolve_xai_http_credentials
        return resolve_xai_http_credentials
    except ImportError as exc:
        _absent(exc, "hermes_cli", "hermes_cli.auth_xai")
    try:
        from tools.xai_http import resolve_xai_http_credentials  # type: ignore[no-redef]
        return resolve_xai_http_credentials
    except ImportError as exc:
        _absent(exc, "tools", "tools.xai_http")
    return None


def credentials(get_env: Optional[GetEnv] = None, resolver: Any = "hermes") -> Tuple[str, str]:
    """(bearer, "subscription" | "api"); TokenError(503) when there is none.

    Hermes' resolver when it has one (SuperGrok first, then XAI_API_KEY, refreshing an expiring sign-in), else
    XAI_API_KEY alone. The resolver's answer is final: reading the key past a resolver that failed would quietly move
    a SuperGrok host to the billed key.
    """
    get_env = get_env or gemini._env_value
    resolve = _resolver() if resolver == "hermes" else resolver
    token, billing = "", ""
    if resolve is None:
        token, billing = str(get_env("XAI_API_KEY") or "").strip(), "api"
    else:
        try:
            found = resolve()
        except Exception:  # noqa: BLE001 - the text could carry detail
            raise gemini.TokenError(503, SIGN_IN_FAILED) from None
        if found is not None and not isinstance(found, dict):
            raise gemini.TokenError(503, SIGN_IN_FAILED)
        if isinstance(found, dict):
            token = str(found.get("api_key") or "").strip()
            billing = "subscription" if found.get("provider") == "xai-oauth" else "api"
    if not token or any(c in token for c in "\r\n"):
        raise gemini.TokenError(503, NO_CREDENTIAL)
    return token, billing


def status(get_env: Optional[GetEnv] = None, resolver: Any = "hermes") -> Dict[str, Any]:
    """For voice/modes: whether this host has an xAI credential and which way it pays, with the model and the voice
    the app puts in its session.update. Whether xAI accepts it is learnt when a call connects."""
    model, voice = model_voice(get_env=get_env)
    try:
        _, billing = credentials(get_env, resolver)
    except gemini.TokenError as exc:
        return {"available": False, "reason": "not_configured" if str(exc) == SIGN_IN_FAILED else "no_sign_in"}
    return {"available": True, "billing": billing, "model": model, "voice": voice}


class _Limiter:
    def __init__(self, limit: int, window: float) -> None:
        self.limit, self.window, self.hits, self.lock = limit, window, [], threading.Lock()

    def acquire(self, clock: Callable[[], float] = time.monotonic) -> None:
        now = clock()
        with self.lock:
            self.hits[:] = [t for t in self.hits if now - t < self.window]
            if len(self.hits) >= self.limit:
                raise gemini.TokenError(429, "Too many Grok Live connections; try again shortly")
            self.hits.append(now)


_limiter = _Limiter(LIMIT, WINDOW_S)
_refused = _Limiter(30, WINDOW_S)
_open = [0]


def close_reason(text: str) -> str:
    return text.encode("utf-8", "replace")[:_CLOSE_REASON_MAX_BYTES].decode("utf-8", "ignore")


def refusal(status_code: int, billing: str) -> Tuple[int, str]:
    if status_code in (401, 403):
        who = "the SuperGrok sign-in" if billing == "subscription" else "XAI_API_KEY"
        return CLOSE_REFUSED, f"xAI refused {who} (HTTP {status_code})"
    if status_code == 429:
        return CLOSE_RATE_LIMITED, "xAI is rate limiting voice (HTTP 429)"
    if 400 <= status_code < 500:
        return CLOSE_REFUSED, f"xAI refused the call (HTTP {status_code})"
    return CLOSE_UNREACHABLE, f"xAI voice is unavailable (HTTP {status_code or 'error'})"


def forwardable_close(code: Optional[int], reason: str) -> Tuple[int, str]:
    """xAI's close as one the app can be sent: xAI's own 3000-4999 codes become the plugin's refusal, so the plugin's
    codes always mean what the plugin says; codes that can't go on the wire become "lost"."""
    if code is not None and 3000 <= code <= 4999:
        return CLOSE_REFUSED, f"xAI closed the call ({code}): {reason}" if reason else f"xAI closed the call ({code})"
    if code is None or code in (1005, 1006, 1015) or not 1000 <= code <= 1014:
        return CLOSE_UNREACHABLE, "The connection to xAI was lost"
    return code, reason


async def authorized(ws: Any) -> bool:
    """The Dashboard's own WebSocket sign-in check: WebSocket upgrades skip its HTTP check, so the socket checks for
    itself. Fails closed on a Hermes without one."""
    try:
        from hermes_cli.web_server_chat import _ws_auth_ok, _ws_request_is_allowed
    except ImportError:
        return False
    try:
        for check in (_ws_auth_ok, _ws_request_is_allowed):
            result = check(ws)
            if inspect.isawaitable(result):
                result = await result
            if not result:
                return False
        return True
    except Exception:  # noqa: BLE001
        return False


class UpstreamRefused(Exception):
    def __init__(self, status_code: int) -> None:
        super().__init__(f"HTTP {status_code}")
        self.status = status_code


class RedirectRefused(UpstreamRefused):
    """A server answered a socket's upgrade with a redirect to another origin, which wasn't followed."""


def ws_origin(url: str) -> Tuple[str, str, int]:
    """(scheme, host, port) of a socket's address, the port its scheme's when unsaid."""
    parts = urllib.parse.urlsplit(url)
    scheme = {"https": "wss", "http": "ws"}.get(parts.scheme.lower(), parts.scheme.lower())
    try:
        port = parts.port
    except ValueError:
        port = None
    return scheme, (parts.hostname or "").lower(), port or (443 if scheme == "wss" else 80)


def refused_redirect(status: int, old: str, new: str) -> Optional[RedirectRefused]:
    """The refusal for a redirect from ``old`` to ``new``, or None when both are one origin."""
    if ws_origin(old) == ws_origin(new):
        return None
    return RedirectRefused(status or 302)


def same_origin_connect(connect: Any) -> Any:
    """``connect`` (the `websockets` client, new or legacy) that won't follow a redirect to another origin.

    Our outgoing sockets carry a key in the handshake (xAI's bearer, the speech server's key). `websockets` follows up
    to ten redirects and, before 16, sent the same headers wherever they led. A redirect within the origin (a path a
    proxy moved) is still followed: it reaches the server the key was for. Taken from hermes-conduit-notifier 0.244.0
    (MIT, see LICENSE-CONDUIT).
    """
    if not isinstance(connect, type):  # a plain function (tests, odd builds): nothing to hook into
        return connect

    class SameOrigin(connect):  # type: ignore[misc, valid-type]
        def process_redirect(self, exc: Exception) -> Any:  # websockets 13+
            followed = super().process_redirect(exc)
            if not isinstance(followed, str):
                return followed
            status = int(getattr(getattr(exc, "response", None), "status_code", 0) or 0)
            return refused_redirect(status, self.uri, followed) or followed

        def handle_redirect(self, uri: str) -> None:  # the legacy client
            old = self._uri
            refusal = refused_redirect(302, old, urllib.parse.urljoin(old, uri))
            if refusal is not None:
                raise refusal
            super().handle_redirect(uri)

    return SameOrigin


def ws_client() -> Tuple[Any, str]:
    """The `websockets` connect Hermes ships, made same-origin, and its headers argument's name."""
    try:
        from websockets.asyncio.client import connect
        return same_origin_connect(connect), "additional_headers"
    except ImportError:  # websockets < 13
        from websockets import connect  # type: ignore[no-redef]
        return same_origin_connect(connect), "extra_headers"


async def connect_xai(url: str, headers: Dict[str, str]) -> Any:
    """xAI's realtime socket, with the `websockets` package Hermes ships; never follows a redirect off xAI."""
    connect, headers_arg = ws_client()
    kwargs: Dict[str, Any] = {headers_arg: headers}
    refused = []
    with contextlib.suppress(ImportError):
        from websockets.exceptions import InvalidStatus
        refused.append(InvalidStatus)
    with contextlib.suppress(ImportError):
        from websockets.exceptions import InvalidStatusCode
        refused.append(InvalidStatusCode)
    try:
        return await connect(url, max_size=MAX_SERVER_FRAME_BYTES, open_timeout=CONNECT_TIMEOUT_S, **kwargs)
    except RedirectRefused:
        raise
    except Exception as exc:
        if refused and isinstance(exc, tuple(refused)):
            response = getattr(exc, "response", None)
            raise UpstreamRefused(int(getattr(response, "status_code", 0) or getattr(exc, "status_code", 0) or 0)) from None
        raise


async def serve(ws: Any, *, check: Callable[[Any], Any] = authorized, setup: Optional[Callable[[], Tuple[str, str, str]]] = None,
                connect: Callable[[str, Dict[str, str]], Any] = connect_xai) -> None:
    """One app call: the sign-in check, the credential, then the relay until either side ends it."""
    ok = await check(ws)
    if not ok:
        try:
            _refused.acquire()
        except gemini.TokenError:
            await ws.close(code=CLOSE_UNAUTHORIZED)
            return
    # Accepted before refusing: a close before the accept reaches the app as a bare HTTP 403.
    await ws.accept()

    async def refuse(code: int, reason: str) -> None:
        with contextlib.suppress(Exception):
            await ws.close(code=code, reason=close_reason(reason))

    if not ok:
        return await refuse(CLOSE_UNAUTHORIZED, "Dashboard sign-in required")

    def default_setup() -> Tuple[str, str, str]:
        _limiter.acquire()
        token, billing = credentials()
        return token, billing, model_voice()[0]

    try:
        token, billing, model = await asyncio.wait_for(asyncio.to_thread(setup or default_setup), timeout=CONNECT_TIMEOUT_S + 10)
    except asyncio.TimeoutError:
        return await refuse(CLOSE_UNREACHABLE, "The Hermes host timed out reading its xAI sign-in")
    except gemini.TokenError as exc:
        code = CLOSE_RATE_LIMITED if exc.status == 429 else CLOSE_NO_CREDENTIAL if str(exc) in (NO_CREDENTIAL, SIGN_IN_FAILED) else CLOSE_FAILED
        return await refuse(code, str(exc))
    except Exception as exc:  # noqa: BLE001 - the type only: the text could quote the credential
        return await refuse(CLOSE_FAILED, f"Grok Live failed on the host ({type(exc).__name__})")
    if _open[0] >= MAX_OPEN:
        return await refuse(CLOSE_RATE_LIMITED, "Too many Grok Live calls are open on this host")
    _open[0] += 1
    try:
        await _relay(ws, refuse, token, billing, model, connect)
    finally:
        _open[0] -= 1


async def _relay(ws: Any, refuse: Callable[[int, str], Any], token: str, billing: str, model: str,
                 connect: Callable[[str, Dict[str, str]], Any]) -> None:
    """One call's relay. The bearer lives only in this call's upgrade headers: never stored or logged."""
    url = f"{GROK_LIVE_URL}?{urllib.parse.urlencode({'model': model})}"
    try:
        upstream = await connect(url, {"Authorization": f"Bearer {token}"})
    except UpstreamRefused as exc:
        return await refuse(*refusal(exc.status, billing))
    except Exception:  # noqa: BLE001
        return await refuse(CLOSE_UNREACHABLE, "Could not reach xAI")

    async def app_to_xai() -> None:
        while True:
            message = await asyncio.wait_for(ws.receive(), timeout=IDLE_S)
            if message.get("type") == "websocket.disconnect":
                return
            text, data = message.get("text"), message.get("bytes")
            size = len(text.encode("utf-8")) if text is not None else len(data or b"")
            if size > MAX_CLIENT_FRAME_BYTES:
                raise ValueError("frame too large")
            if text is not None:
                await upstream.send(text)
            elif data is not None:
                await upstream.send(data)

    async def xai_to_app() -> None:
        async for frame in upstream:
            if isinstance(frame, str):
                await ws.send_text(frame)
            else:
                await ws.send_bytes(bytes(frame))

    try:
        from websockets.exceptions import ConnectionClosed
    except ImportError:
        ConnectionClosed = ()  # type: ignore[assignment,misc]

    outbound = asyncio.create_task(app_to_xai())
    inbound = asyncio.create_task(xai_to_app())
    try:
        done, _ = await asyncio.wait({outbound, inbound}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        # Also on cancellation: the tasks and the credentialed socket never outlive the call.
        for task in (outbound, inbound):
            task.cancel()
        with contextlib.suppress(Exception):
            await upstream.close()
        await asyncio.gather(outbound, inbound, return_exceptions=True)
    outbound_failure = None if outbound.cancelled() else outbound.exception()
    if outbound in done and not isinstance(outbound_failure, ConnectionClosed):
        if isinstance(outbound_failure, ValueError):
            await refuse(1009, "Frame too large")
        elif isinstance(outbound_failure, asyncio.TimeoutError):
            await refuse(1000, "Idle for too long")
        return  # the app hung up
    await refuse(*forwardable_close(getattr(upstream, "close_code", None), str(getattr(upstream, "close_reason", "") or "")))
