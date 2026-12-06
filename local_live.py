"""Local Live: a live call through the user's own speech server, where the agent itself writes every reply.

The speech server (Hugging Face speech-to-speech, or any server speaking OpenAI's Realtime WebSocket events) listens,
decides when the user has finished and speaks the reply, asking an OpenAI-compatible "model address" for the words.
For Local Live that model address is this plugin:

    app -> voice/local-socket -> the speech server        (the call's audio, relayed by this host)
    speech server -> voice/local/v1/chat/completions       (each turn, with this plugin's key)
    plugin -> app: pluk.turn {turn_id, text}               (on the call's socket)
    the app sends the words to the agent's conversation and streams the reply back as pluk.turn.delta, pluk.turn.done
    plugin -> speech server: the reply, as streamed chat completions

So the agent answers in the conversation the call belongs to, with its own tools and memory. The speech server needs no
exposure beyond this host, and the app reaches only the Dashboard. The speech server can't sign in to the Dashboard, so
the two model routes take a key of this plugin's instead (`hermes pluk-notify local-live` prints it with the server's
flags), through Hermes' token-route seam (hermes_cli.dashboard_auth.token_auth), which only affects those paths. A
Hermes without the seam says Local Live is unavailable. One call at a time: a turn goes to the newest.

Config: voice.speech_server {url, api_key, model, voice} in the Hermes config, as Conduit's. Plain ws:// reaches only
private, loopback, link-local and Tailscale addresses or LAN-style names; anything public needs wss://.

Taken from hermes-conduit-notifier's dashboard/api/local_live.py and speech_server.py (MIT, (c) 2026 Hermes Conduit
contributors; see LICENSE-CONDUIT), reduced to one profile, one call, and the agent answering each turn.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import ipaddress
import itertools
import json
import os
import secrets
import socket
import sys
import tempfile
import threading
import time
import urllib.parse
import uuid
from typing import Any, Callable, Dict, List, Optional, Tuple

from . import gemini, grok_live

MOUNT = "/api/plugins/pluk_notify"
MODEL_PATH = "/voice/local/v1"
TOKEN_PATHS = (MOUNT + MODEL_PATH + "/chat/completions", MOUNT + MODEL_PATH + "/models")
KEY_FILE = "local-live.json"
KEY_PREFIX = "pll1"
PROVIDER_NAME = "pluk-local-live"
MODEL_ID = "pluk"
DEFAULT_PATH = "/v1/realtime"

CONNECT_TIMEOUT_S = 5.0
# The app sends the microphone throughout the call, silence included.
IDLE_S = 120.0
MAX_CLIENT_FRAME_BYTES = 256 * 1024
MAX_SERVER_FRAME_BYTES = 4 * 1024 * 1024
# Between pieces of a reply from the app: an agent with tools can be slow.
TURN_IDLE_S = 90.0
TURN_MAX_S = 600.0
MAX_BODY_BYTES = 512 * 1024
MAX_TURN_CHARS = 4_000
MAX_DELTA_CHARS = 8_000
MAX_REPLY_CHARS = 32_000
REQUEST_LIMIT = 120
AUTH_WAIT_S = 600.0

CLOSE_NOT_CONFIGURED = 4503
CLOSE_UNAUTHORIZED = 4401
CLOSE_BUSY = 4429
CLOSE_REFUSED = 4400
CLOSE_UNREACHABLE = 4502

NOT_CONFIGURED = "No speech server is set on this Hermes host (voice.speech_server.url)."
UNAVAILABLE = "This Hermes can't take the speech server's key (no dashboard token routes). Update Hermes to use Local Live."
NO_CALL_REPLY = "There is no Local Live call right now."
REPLY_FAILED = "The reply broke off before it finished."
_LAN_SUFFIXES = (".local", ".lan", ".home", ".internal", ".home.arpa", ".localdomain", ".ts.net")
_CGNAT = ipaddress.ip_network("100.64.0.0/10")  # Tailscale addresses


# ---------------------------------------------------------------- the speech server's settings

def settings() -> Dict[str, Any]:
    """The config's voice.speech_server block, or {}."""
    try:
        from hermes_cli.config import load_config
        config = load_config()
    except Exception:  # noqa: BLE001
        return {}
    voice = config.get("voice") if isinstance(config, dict) else None
    server = voice.get("speech_server") if isinstance(voice, dict) else None
    return server if isinstance(server, dict) else {}


def _plain_name(value: Any) -> str:
    text = str(value or "").strip()
    return text if 0 < len(text) <= 128 and all(0x20 < ord(c) != 0x7F for c in text) else ""


def host_is_private(host: str) -> bool:
    """Loopback, private, link-local or Tailscale address, or a LAN-style name (judged by its shape, never resolved)."""
    name = host.strip("[]").lower().rstrip(".")
    try:
        address = ipaddress.ip_address(name)
    except ValueError:
        try:
            address = ipaddress.IPv4Address(socket.inet_aton(name))  # shorthand IPv4 a resolver still dials
        except (OSError, ValueError):
            return name == "localhost" or "." not in name or name.endswith(_LAN_SUFFIXES)
    if address.version == 4 and address in _CGNAT:
        return True
    return address.is_loopback or address.is_private or address.is_link_local


def server_url(raw: Any) -> str:
    """The configured address as the WebSocket URL to dial; TokenError(503) saying what is wrong."""
    text = str(raw or "").strip()
    if not text:
        raise gemini.TokenError(503, NOT_CONFIGURED)
    if "://" not in text:
        text = "ws://" + text
    try:
        parts = urllib.parse.urlsplit(text)
        port = parts.port
    except ValueError:
        raise gemini.TokenError(503, "The speech server address is not valid.") from None
    scheme = {"http": "ws", "https": "wss"}.get(parts.scheme.lower(), parts.scheme.lower())
    host = parts.hostname or ""
    if scheme not in ("ws", "wss") or not host or parts.username or parts.password or parts.fragment \
            or any(ord(c) <= 0x20 or ord(c) == 0x7F for c in text):
        raise gemini.TokenError(503, "The speech server address must look like ws://host:8765/v1/realtime.")
    if scheme == "ws" and not host_is_private(host):
        raise gemini.TokenError(503, f"{host} is a public address, so the speech server needs wss://.")
    netloc = f"[{host}]" if ":" in host else host
    if port is not None:
        netloc = f"{netloc}:{port}"
    path = parts.path if parts.path not in ("", "/") else DEFAULT_PATH
    return urllib.parse.urlunsplit((scheme, netloc, path, parts.query, ""))


def target(found: Optional[Dict[str, Any]] = None) -> Tuple[str, str]:
    """(url, key) of the speech server; TokenError(503) when unset or invalid. The model, when set, goes in the URL."""
    found = settings() if found is None else found
    url = server_url(found.get("url"))
    model = _plain_name(found.get("model"))
    if model:
        parts = urllib.parse.urlsplit(url)
        query = urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
        if not any(name == "model" for name, _ in query):
            url = urllib.parse.urlunsplit(parts._replace(query=urllib.parse.urlencode(query + [("model", model)])))
    key = str(found.get("api_key") or "").strip()
    if any(ord(c) < 0x20 or ord(c) == 0x7F for c in key):
        raise gemini.TokenError(503, "The speech server key contains a control character.")
    return url, key


def with_voice(text: str, voice: str) -> str:
    """A session.update from the app with the configured voice, unless it names one."""
    if not voice or '"session.update"' not in text:
        return text
    try:
        frame = json.loads(text)
    except (ValueError, RecursionError):
        return text
    session = frame.get("session") if isinstance(frame, dict) and frame.get("type") == "session.update" else None
    if not isinstance(session, dict):
        return text
    audio = session.get("audio")
    if isinstance(audio, dict):
        output = audio.get("output")
        if not isinstance(output, dict):
            output = audio["output"] = {}
        output.setdefault("voice", voice)
    else:
        session.setdefault("voice", voice)
    return json.dumps(frame)


# ---------------------------------------------------------------- the speech server's key for the model routes

def _key_path() -> str:
    from . import store
    return os.path.join(str(store.data_dir()), KEY_FILE)


def read_key(path: Optional[str] = None) -> str:
    try:
        with open(path or _key_path(), encoding="utf-8") as handle:
            data = json.load(handle)
    except FileNotFoundError:
        return ""
    key = data.get("api_key") if isinstance(data, dict) else None
    return key if isinstance(key, str) and key.startswith(KEY_PREFIX + ".") else ""


_key_lock = threading.Lock()
_verified: Dict[str, float] = {}
VERIFIED_TTL_S = 30.0


def key(rotate: bool = False, path: Optional[str] = None) -> str:
    """The key the speech server sends to the model routes: made on first use, or anew with ``rotate``."""
    path = path or _key_path()
    with _key_lock:
        current = "" if rotate else read_key(path)
        if current:
            return current
        made = f"{KEY_PREFIX}.{secrets.token_urlsafe(32)}"
        os.makedirs(os.path.dirname(path), exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".local-live-")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump({"version": 1, "api_key": made, "created_at": int(time.time())}, handle)
            os.chmod(tmp, 0o600)
            os.replace(tmp, path)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            raise
        _verified.clear()
        return made


def key_is_right(token: str, path: Optional[str] = None) -> bool:
    """Whether ``token`` is the speech server's key (verified lately, or checked against the file)."""
    if not isinstance(token, str) or not token.startswith(KEY_PREFIX + ".") or len(token) > 256:
        return False
    digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
    now = time.monotonic()
    with _key_lock:
        if _verified.get(digest, 0) > now:
            return True
    stored = read_key(path)
    if stored and hmac.compare_digest(stored.encode("utf-8"), token.encode("utf-8")):
        with _key_lock:
            _verified[digest] = now + VERIFIED_TTL_S
        return True
    return False


def _provider() -> Any:
    from hermes_cli.dashboard_auth.base import DashboardAuthProvider, TokenPrincipal

    class LocalLiveKeyProvider(DashboardAuthProvider):
        """The speech server's key, for Local Live's model routes and nothing else."""

        name = PROVIDER_NAME
        display_name = "PLUK Local Live (speech server key)"
        supports_token = True
        supports_session = False

        def verify_token(self, *, token: str) -> Any:
            if not key_is_right(token or ""):
                return None
            return TokenPrincipal(principal="local-live", provider=self.name, scopes=("local-live",))

        def start_login(self, *, redirect_uri: str) -> Any:
            raise NotImplementedError("The Local Live key is for the speech server, not for signing in")

        def complete_login(self, *args: Any, **kwargs: Any) -> Any:
            raise NotImplementedError("The Local Live key is for the speech server, not for signing in")

        def verify_session(self, *args: Any, **kwargs: Any) -> Any:
            return None

        def refresh_session(self, *args: Any, **kwargs: Any) -> Any:
            raise NotImplementedError("The Local Live key is for the speech server, not for signing in")

        def revoke_session(self, *args: Any, **kwargs: Any) -> None:
            return None

    return LocalLiveKeyProvider()


_auth: Dict[str, Any] = {"ready": False, "reason": "Local Live is starting", "started": False}
_auth_lock = threading.Lock()


def _register_auth() -> None:
    """Registers the key and the model routes once the Dashboard has decided its own sign-in (registered before, a
    token-only provider would count as the sign-in a public Dashboard must have)."""
    try:
        from hermes_cli.dashboard_auth import registry, token_auth
    except ImportError:
        _auth.update(ready=False, reason=UNAVAILABLE)
        return
    web_server = sys.modules.get("hermes_cli.web_server")
    app = getattr(web_server, "app", None)
    deadline = time.monotonic() + AUTH_WAIT_S
    while app is None or getattr(app.state, "auth_required", None) is None:
        if time.monotonic() > deadline:
            _auth.update(ready=False, reason="The Dashboard hasn't started serving", retry=True)
            return
        time.sleep(0.5)
        app = getattr(sys.modules.get("hermes_cli.web_server"), "app", None)
    if getattr(app.state, "auth_required", False) and not [p for p in registry.list_providers() if p.name != PROVIDER_NAME]:
        _auth.update(ready=False, reason="The Dashboard has no sign-in provider")
        return
    try:
        if registry.get_provider(PROVIDER_NAME) is None:
            registry.register_provider(_provider())
        for path in TOKEN_PATHS:
            token_auth.register_token_route(path)
    except Exception as exc:  # noqa: BLE001 - Local Live off, never the Dashboard
        _auth.update(ready=False, reason=f"Hermes refused Local Live's key ({type(exc).__name__})", retry=True)
        return
    _auth.update(ready=True, reason=None)


def _register_thread() -> None:
    _auth["retry"] = False
    try:
        _register_auth()
    except Exception as exc:  # noqa: BLE001
        _auth.update(ready=False, reason=f"Local Live couldn't start ({type(exc).__name__})", retry=True)
    finally:
        if _auth.get("retry"):
            with _auth_lock:
                _auth["started"] = False


def start_auth() -> None:
    """Once per Dashboard process (again after a failure that may pass); nothing outside the Dashboard."""
    with _auth_lock:
        if _auth["started"]:
            return
        if "hermes_cli.web_server" not in sys.modules:
            _auth.update(ready=False, reason="Local Live runs in the Hermes Dashboard")
            return
        _auth["started"] = True
    try:
        threading.Thread(target=_register_thread, name="pluk-local-live-auth", daemon=True).start()
    except RuntimeError:
        _auth.update(ready=False, reason="Local Live couldn't start; it will try again")
        with _auth_lock:
            _auth["started"] = False


def status(found: Optional[Dict[str, Any]] = None, auth_ready: Optional[bool] = None) -> Dict[str, Any]:
    """For voice/modes: whether a call can run, else a reason code (never the key or the address)."""
    found = settings() if found is None else found
    if not str(found.get("url") or "").strip():
        return {"available": False, "reason": "no_server"}
    try:
        target(found)
    except gemini.TokenError:
        return {"available": False, "reason": "not_configured"}
    ready = bool(_auth.get("ready")) if auth_ready is None else auth_ready
    if not ready:
        return {"available": False, "reason": "old_hermes"}
    return {"available": True}


def server_flags(address: str, api_key: str) -> str:
    """Hugging Face speech-to-speech's flags that point its language model at this plugin."""
    base = address.rstrip("/") + MOUNT + MODEL_PATH
    return (f"--llm_backend chat-completions --responses_api_base_url {base} --responses_api_api_key {api_key} "
            f"--model_name {MODEL_ID} --stream_batch_sentences 1")


# ---------------------------------------------------------------- the call and its turns

class Turn:
    def __init__(self, turn_id: str) -> None:
        self.turn_id = turn_id
        self.frames: "asyncio.Queue[Tuple[str, str]]" = asyncio.Queue()
        self.chars = 0


class Call:
    """The app's end of a call: where the speech server's turns are sent."""

    def __init__(self, send_text: Callable[[str], Any]) -> None:
        self._send_text = send_text
        self.send_lock = asyncio.Lock()
        self.turn_lock = asyncio.Lock()
        self.turns: Dict[str, Turn] = {}
        self.numbers = itertools.count(1)
        self.closed = False

    async def send(self, payload: Dict[str, Any]) -> bool:
        if self.closed:
            return False
        try:
            async with self.send_lock:
                await self._send_text(json.dumps(payload))
            return True
        except Exception:  # noqa: BLE001 - a gone app ends the turn, not the request
            return False

    async def start_turn(self, text: str) -> Optional[Turn]:
        """One turn at a time: the speech server has moved on from any earlier one."""
        async with self.turn_lock:
            for old in list(self.turns.values()):
                await self.cancel_turn(old)
            turn = Turn(f"t{next(self.numbers)}")
            self.turns[turn.turn_id] = turn
            if not await self.send({"type": "pluk.turn", "turn_id": turn.turn_id, "text": text}):
                self.turns.pop(turn.turn_id, None)
                return None
            return turn

    async def cancel_turn(self, turn: Turn) -> None:
        if self.turns.pop(turn.turn_id, None) is not None:
            turn.frames.put_nowait(("done", ""))
            await self.send({"type": "pluk.turn.cancel", "turn_id": turn.turn_id})

    def intercept(self, text: str) -> bool:
        """A frame from the app: True for the plugin's own (turn replies, pings), which go no further."""
        if '"pluk.' not in text:
            return False
        try:
            frame = json.loads(text)
        except (ValueError, RecursionError):
            return False
        kind = frame.get("type") if isinstance(frame, dict) else None
        if not isinstance(kind, str) or not kind.startswith("pluk."):
            return False
        turn = self.turns.get(str(frame.get("turn_id") or ""))
        if turn is None:
            return True
        if kind == "pluk.turn.delta":
            delta = frame.get("text")
            if isinstance(delta, str) and delta and turn.chars < MAX_REPLY_CHARS:
                delta = delta[:min(MAX_DELTA_CHARS, MAX_REPLY_CHARS - turn.chars)]
                turn.chars += len(delta)
                turn.frames.put_nowait(("delta", delta))
        elif kind == "pluk.turn.done":
            self.turns.pop(turn.turn_id, None)
            turn.frames.put_nowait(("done", ""))
        elif kind == "pluk.turn.error":
            # The agent's reply broke off: a failure, never a finished short reply (after Conduit's fix, 0.238).
            self.turns.pop(turn.turn_id, None)
            turn.frames.put_nowait(("failed", ""))
        return True

    def close(self) -> None:
        self.closed = True
        for turn in list(self.turns.values()):
            # The call ended under a turn: what was said so far is unfinished.
            turn.frames.put_nowait(("failed", ""))
        self.turns.clear()


_calls: List[Call] = []


def active_call() -> Optional[Call]:
    open_calls = [c for c in _calls if not c.closed]
    return open_calls[-1] if open_calls else None


# Frames some servers send under both of OpenAI Realtime's names: the first name a connection uses is the one it keeps.
_DIALECT_PAIRS = (
    ("response.audio.delta", "response.output_audio.delta"),
    ("response.audio.done", "response.output_audio.done"),
    ("response.audio_transcript.delta", "response.output_audio_transcript.delta"),
    ("response.audio_transcript.done", "response.output_audio_transcript.done"),
    ("response.text.delta", "response.output_text.delta"),
    ("response.text.done", "response.output_text.done"),
)
_DIALECT_OTHER = {name: other for pair in _DIALECT_PAIRS for name, other in (pair, pair[::-1])}


class Dialect:
    def __init__(self) -> None:
        self.dropped: "set[str]" = set()

    def keeps(self, text: str) -> bool:
        if '"response.' not in text:
            return True
        try:
            event = json.loads(text)
        except (ValueError, RecursionError):
            return True
        kind = event.get("type") if isinstance(event, dict) else None
        other = _DIALECT_OTHER.get(kind) if isinstance(kind, str) else None
        if other is None:
            return True
        if kind in self.dropped:
            return False
        self.dropped.add(other)
        return True


async def serve(ws: Any, *, check: Callable[[Any], Any] = grok_live.authorized,
                setup: Optional[Callable[[], Tuple[str, str, str]]] = None,
                connect: Optional[Callable[[str, Dict[str, str]], Any]] = None) -> None:
    """One app call: the sign-in check, the speech server's address, then the relay with the turns."""
    start_auth()
    ok = await check(ws)
    if not ok:
        await ws.close(code=CLOSE_UNAUTHORIZED)
        return
    await ws.accept()

    async def refuse(code: int, reason: str) -> None:
        with contextlib.suppress(Exception):
            await ws.close(code=code, reason=grok_live.close_reason(reason))

    def default_setup() -> Tuple[str, str, str]:
        found = settings()
        url, server_key = target(found)
        return url, server_key, _plain_name(found.get("voice"))

    try:
        url, server_key, voice = await asyncio.wait_for(asyncio.to_thread(setup or default_setup), timeout=10.0)
    except gemini.TokenError as exc:
        return await refuse(CLOSE_NOT_CONFIGURED, str(exc))
    except Exception as exc:  # noqa: BLE001
        return await refuse(CLOSE_UNREACHABLE, f"Local Live failed on the host ({type(exc).__name__})")
    if active_call() is not None:
        return await refuse(CLOSE_BUSY, "A Local Live call is already running on this Hermes host")
    call = Call(ws.send_text)
    _calls.append(call)
    try:
        await _relay(ws, refuse, call, url, server_key, voice, connect or _connect)
    finally:
        call.close()
        with contextlib.suppress(ValueError):
            _calls.remove(call)


async def _connect(url: str, headers: Dict[str, str]) -> Any:
    try:
        from websockets.asyncio.client import connect
        kwargs: Dict[str, Any] = {"additional_headers": headers}
    except ImportError:  # websockets < 13
        from websockets import connect  # type: ignore[no-redef]
        kwargs = {"extra_headers": headers}
    return await connect(url, max_size=MAX_SERVER_FRAME_BYTES, open_timeout=CONNECT_TIMEOUT_S, **kwargs)


async def _relay(ws: Any, refuse: Callable[[int, str], Any], call: Call, url: str, server_key: str, voice: str,
                 connect: Callable[[str, Dict[str, str]], Any]) -> None:
    try:
        upstream = await connect(url, {"Authorization": f"Bearer {server_key}"} if server_key else {})
    except Exception:  # noqa: BLE001 - the type only: the text could quote the request
        return await refuse(CLOSE_UNREACHABLE, "Could not reach the speech server from the Hermes host")

    async def app_to_server() -> None:
        while True:
            message = await asyncio.wait_for(ws.receive(), timeout=IDLE_S)
            if message.get("type") == "websocket.disconnect":
                return
            text, data = message.get("text"), message.get("bytes")
            size = len(text.encode("utf-8")) if text is not None else len(data or b"")
            if size > MAX_CLIENT_FRAME_BYTES:
                raise ValueError("frame too large")
            if text is not None:
                if call.intercept(text):
                    continue
                await upstream.send(with_voice(text, voice))
            elif data is not None:
                await upstream.send(data)

    dialect = Dialect()

    async def server_to_app() -> None:
        async for frame in upstream:
            if isinstance(frame, str) and not dialect.keeps(frame):
                continue
            async with call.send_lock:
                if isinstance(frame, str):
                    await ws.send_text(frame)
                else:
                    await ws.send_bytes(bytes(frame))

    try:
        from websockets.exceptions import ConnectionClosed
    except ImportError:
        ConnectionClosed = ()  # type: ignore[assignment,misc]

    outbound = asyncio.create_task(app_to_server())
    inbound = asyncio.create_task(server_to_app())
    try:
        done, _ = await asyncio.wait({outbound, inbound}, return_when=asyncio.FIRST_COMPLETED)
    finally:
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
        return
    code = getattr(upstream, "close_code", None)
    reason = str(getattr(upstream, "close_reason", "") or "")
    if code is not None and 3000 <= code <= 4999:
        await refuse(CLOSE_REFUSED, f"The speech server closed the connection ({code})")
    elif code is None or code in (1005, 1006, 1015) or not 1000 <= code <= 1014:
        await refuse(CLOSE_UNREACHABLE, "The connection to the speech server was lost")
    else:
        await refuse(code, reason)


# ---------------------------------------------------------------- the model routes the speech server asks

class ReplyFailed(Exception):
    pass


_requests = grok_live._Limiter(REQUEST_LIMIT, 60.0)


def user_text(body: Any) -> Optional[str]:
    """The newest user message's text: the turn (the agent keeps the history). None when the body is not a chat."""
    messages = body.get("messages") if isinstance(body, dict) else None
    if not isinstance(messages, list):
        return None
    for message in reversed(messages):
        if not isinstance(message, dict) or message.get("role") != "user":
            continue
        content = message.get("content")
        if isinstance(content, list):
            content = " ".join(part["text"] for part in content if isinstance(part, dict)
                               and part.get("type") in ("text", "input_text") and isinstance(part.get("text"), str))
        if not isinstance(content, str):
            return ""
        return " ".join(content.split())[:MAX_TURN_CHARS]
    return ""


def _chunk(completion_id: str, created: int, delta: Dict[str, Any], finish: Optional[str] = None) -> str:
    chunk = {"id": completion_id, "object": "chat.completion.chunk", "created": created, "model": MODEL_ID,
             "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
    return f"data: {json.dumps(chunk)}\n\n"


def models() -> Dict[str, Any]:
    return {"object": "list", "data": [{"id": MODEL_ID, "object": "model", "owned_by": "pluk"}]}


async def reply(body: Any, spawn: Callable[[Any], Any] = asyncio.ensure_future) -> Tuple[bool, Any]:
    """One turn the speech server asks for: (stream, the words as an async iterator) or raises ValueError for a body
    that is not a chat. The words come from the app, which asks the agent; a fixed line when there is no call."""
    text = user_text(body)
    if text is None:
        raise ValueError("Missing or invalid 'messages' field")
    _requests.acquire()
    stream = isinstance(body, dict) and body.get("stream") is True
    call = active_call()
    turn = await call.start_turn(text) if call is not None and text else None

    async def words() -> Any:
        try:
            if turn is None:
                if call is None:
                    yield NO_CALL_REPLY
                return
            deadline = time.monotonic() + TURN_MAX_S
            while True:
                remaining = min(TURN_IDLE_S, deadline - time.monotonic())
                if remaining <= 0:
                    raise ReplyFailed("The turn ran out of time")
                try:
                    kind, delta = await asyncio.wait_for(turn.frames.get(), timeout=remaining)
                except asyncio.TimeoutError:
                    raise ReplyFailed("The turn went quiet") from None
                if kind == "done":
                    return
                if kind == "failed":
                    raise ReplyFailed("The agent's reply broke off")
                yield delta
        finally:
            # The server stopped listening (the user talked over the reply) or the reply ended: the app hears it's over.
            if call is not None and turn is not None:
                spawn(call.cancel_turn(turn))

    return stream, words()


async def completion(body: Any) -> Tuple[int, Any]:
    """The route's answer: (status, JSON) when not streamed, (200, SSE lines as an async iterator) when streamed."""
    stream, words = await reply(body)
    completion_id = f"chatcmpl-pluk-{uuid.uuid4().hex[:24]}"
    created = int(time.time())
    if not stream:
        try:
            text = "".join([delta async for delta in words])
        except ReplyFailed:
            return 502, {"detail": REPLY_FAILED}
        return 200, {"id": completion_id, "object": "chat.completion", "created": created, "model": MODEL_ID,
                     "choices": [{"index": 0, "message": {"role": "assistant", "content": text}, "finish_reason": "stop"}]}

    async def events() -> Any:
        try:
            yield _chunk(completion_id, created, {"role": "assistant"})
            async for delta in words:
                yield _chunk(completion_id, created, {"content": delta}) if delta else ": keepalive\n\n"
            yield _chunk(completion_id, created, {}, finish="stop")
            yield "data: [DONE]\n\n"
        except ReplyFailed:
            # The words so far are out already: the stream ends in an error, never a "stop" that says it finished.
            yield "data: " + json.dumps({"error": {"type": "server_error", "code": "local_live_reply_failed", "message": REPLY_FAILED}}) + "\n\n"
            yield "data: [DONE]\n\n"

    return 200, events()


def is_speech_server(request: Any) -> bool:
    """Whether the Dashboard let this request in on the speech server's key (and not some other sign-in)."""
    principal = getattr(getattr(request, "state", None), "token_principal", None)
    return getattr(principal, "provider", None) == PROVIDER_NAME
