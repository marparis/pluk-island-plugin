"""The ways this host can call an agent, for the app's Call menu, and Qwen Live's temporary key.

The app shows only the modes the user's own server can do. It asks here once,
when the menu opens: each mode says whether it is available and, when it is
not, a short reason code. No key, no key's length, nothing of its value is
ever returned or logged.

    classic  always: Hermes' own speech-to-text and voice, and the agent answers
    gemini   GEMINI_API_KEY (or GOOGLE_API_KEY) on this host (gemini.py mints the token)
    qwen     DASHSCOPE_API_KEY and an Alibaba Cloud workspace on this host
    gpt      Hermes' ChatGPT sign-in (OpenAI Codex), else an OpenAI key the config allows; says which ("billing")
    grok     Hermes' SuperGrok sign-in, else XAI_API_KEY; says which ("billing"), with the model and voice (grok_live.py)
    local    the user's own speech server (voice.speech_server.url), the agent answering each turn (local_live.py)

Qwen Live is taken from hermes-conduit-notifier's dashboard/api/gemini_qwen_live.py
(MIT, (c) 2026 Hermes Conduit contributors): the phone talks to Alibaba Cloud
directly, with a temporary key this host asks Alibaba for, per call. A failed
mint never falls back to the permanent key. The settings may carry PLUK_ or
Conduit's CONDUIT_ prefix, so a server set up for Conduit works as it is.
"""

from __future__ import annotations

import json
import math
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional

from . import gemini, gpt_live, grok_live, local_live

MODES = ("classic", "gemini", "qwen", "gpt", "grok", "local")

QWEN_DEFAULT_MODEL = "qwen3.8-omni-flash-realtime"
QWEN_DEFAULT_VOICE = "Tina"
QWEN_DOMAINS = {"cn-beijing": "dashscope.aliyuncs.com", "ap-southeast-1": "dashscope-intl.aliyuncs.com"}
REQUEST_TIMEOUT_S = 15.0
MINT_LIMIT = 20
MINT_WINDOW_S = 60.0

GetEnv = Callable[[str], Optional[str]]


def _setting(get_env: GetEnv, name: str) -> str:
    """PLUK_<name>, else Conduit's CONDUIT_<name>."""
    return str(get_env("PLUK_" + name) or get_env("CONDUIT_" + name) or "").strip()


def qwen_settings(get_env: GetEnv) -> Dict[str, str]:
    region = _setting(get_env, "QWEN_LIVE_REGION") or "cn-beijing"
    if region not in QWEN_DOMAINS:
        raise gemini.TokenError(503, "PLUK_QWEN_LIVE_REGION must be cn-beijing or ap-southeast-1")
    workspace = _setting(get_env, "QWEN_LIVE_WORKSPACE")
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", workspace):
        raise gemini.TokenError(503, "Set PLUK_QWEN_LIVE_WORKSPACE to the Alibaba Cloud workspace ID")
    model = _setting(get_env, "QWEN_LIVE_MODEL") or QWEN_DEFAULT_MODEL
    if not re.fullmatch(r"qwen[A-Za-z0-9._-]*realtime[A-Za-z0-9._-]*", model):
        raise gemini.TokenError(503, "Set a Qwen Realtime model in PLUK_QWEN_LIVE_MODEL")
    voice = _setting(get_env, "QWEN_LIVE_VOICE") or QWEN_DEFAULT_VOICE
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,63}", voice):
        raise gemini.TokenError(503, "Set a Qwen voice name (letters, digits, - or _) in PLUK_QWEN_LIVE_VOICE")
    return {
        "model": model,
        "voice": voice,
        "token_url": f"https://{QWEN_DOMAINS[region]}/api/v1/tokens?expire_in_seconds=120",
        "websocket_url": f"wss://{workspace}.{region}.maas.aliyuncs.com/api-ws/v1/realtime?" + urllib.parse.urlencode({"model": model}),
    }


def _qwen_status(get_env: GetEnv) -> Dict[str, Any]:
    if not str(get_env("DASHSCOPE_API_KEY") or "").strip():
        return {"available": False, "reason": "no_api_key"}
    try:
        qwen_settings(get_env)
    except gemini.TokenError:
        return {"available": False, "reason": "not_configured"}
    return {"available": True}


def modes(get_env: Optional[GetEnv] = None) -> List[Dict[str, Any]]:
    """Every mode this plugin knows, in the menu's order, each with whether this host can do it."""
    get_env = get_env or gemini._env_value
    out: List[Dict[str, Any]] = [{"mode": "classic", "available": True}]
    try:
        has_google = gemini.resolve_api_key(get_env) is not None
    except Exception:  # noqa: BLE001
        has_google = False
    out.append({"mode": "gemini", "available": True} if has_google else {"mode": "gemini", "available": False, "reason": "no_api_key"})
    try:
        out.append({"mode": "qwen", **_qwen_status(get_env)})
    except Exception:  # noqa: BLE001
        out.append({"mode": "qwen", "available": False, "reason": "not_configured"})
    try:
        out.append({"mode": "gpt", **gpt_live.status(get_env=get_env)})
    except Exception:  # noqa: BLE001
        out.append({"mode": "gpt", "available": False, "reason": "not_configured"})
    try:
        out.append({"mode": "grok", **grok_live.status(get_env=get_env)})
    except Exception:  # noqa: BLE001
        out.append({"mode": "grok", "available": False, "reason": "not_configured"})
    try:
        out.append({"mode": "local", **local_live.status()})
    except Exception:  # noqa: BLE001
        out.append({"mode": "local", "available": False, "reason": "not_configured"})
    return out


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:  # a redirect would resend the key to wherever it points
        return None


_opener = urllib.request.build_opener(_NoRedirect)


def _post(request: urllib.request.Request) -> Any:
    with _opener.open(request, timeout=REQUEST_TIMEOUT_S) as response:
        return json.loads(response.read(64 * 1024))


_mints: list[float] = []
_mints_lock = threading.Lock()


def _limited(clock: Callable[[], float]) -> None:
    now = clock()
    with _mints_lock:
        _mints[:] = [t for t in _mints if now - t < MINT_WINDOW_S]
        if len(_mints) >= MINT_LIMIT:
            raise gemini.TokenError(429, "Too many voice calls were started; try again in a minute")
        _mints.append(now)


def mint_qwen(
    get_env: Optional[GetEnv] = None,
    post: Optional[Callable[[urllib.request.Request], Any]] = None,
    clock: Callable[[], float] = time.monotonic,
    wall: Callable[[], float] = time.time,
) -> Dict[str, Any]:
    """A DashScope temporary key (POST /api/v1/tokens: `token`, `expires_at` in Unix seconds) for one Qwen Live call."""
    get_env = get_env or gemini._env_value
    key = str(get_env("DASHSCOPE_API_KEY") or "").strip()
    if not key:
        raise gemini.TokenError(503, "DASHSCOPE_API_KEY is not set on this Hermes host")
    settings = qwen_settings(get_env)
    _limited(clock)
    request = urllib.request.Request(settings["token_url"], data=b"", method="POST", headers={"Authorization": f"Bearer {key}"})
    try:
        result = (post or _post)(request)
    except urllib.error.HTTPError as exc:
        raise gemini.TokenError(502, f"Alibaba Cloud refused the temporary key request (HTTP {exc.code})") from None
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        raise gemini.TokenError(502, "Could not reach Alibaba Cloud") from None
    token = result.get("token") if isinstance(result, dict) else None
    expiry = result.get("expires_at") if isinstance(result, dict) else None
    now = wall()
    if (not isinstance(token, str) or not token.startswith("st-") or not isinstance(expiry, (int, float))
            or isinstance(expiry, bool) or not math.isfinite(expiry) or not now < expiry <= now + 1800):
        raise gemini.TokenError(502, "Alibaba Cloud returned an unusable temporary key")
    return {
        "token": token,
        "expires_at": datetime.fromtimestamp(expiry, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "model": settings["model"],
        "voice": settings["voice"],
        "websocket_url": settings["websocket_url"],
    }
