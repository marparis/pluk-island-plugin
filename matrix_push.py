"""The user's Matrix server's push gateway (docs/PLAN_MESSAGERIE_ESSAI.md, lot 3 bis).

A Matrix server tells a "push gateway" when a message should ring a phone
(https://spec.matrix.org/v1.12/push-gateway-api/). PLUK registers its pusher in
"event_id_only" form, so what arrives here is a room id, an event id and a count,
never a message's text or sender. This module checks the call, finds the paired
phone the pusher names (its pushkey is the phone's PLUK device id), and sends it
that id, sealed for that phone, through the Firebase path the agents' notifications
take. The phone wakes, reads that one message on the Matrix server and shows it.

The server's call carries no credential of its own: the reverse proxy in front of
Hermes (Traefik on the user's server) adds this plugin's gateway key as a bearer
token on the one path it forwards, and only for calls from the server itself
(GUIDE_ESSAI_MESSAGERIE.md, step 7). The key is made here once, kept in the
plugin's folder (mode 600), and never sent anywhere by this plugin.

    POST /matrix/notify     the Matrix server's call (through the proxy), answered as the spec says
    GET  /matrix/push       whether this host is ready for it (no secret), and the path the app registers
"""

from __future__ import annotations

import hmac
import os
import re
import secrets
import threading
from pathlib import Path
from typing import Any, Optional

NOTIFY_PATH = "/api/plugins/pluk_notify/matrix/notify"
# What the Matrix server calls; the proxy forwards it to NOTIFY_PATH. The app registers https://<server>/<this>.
GATEWAY_PATH = "/_matrix/push/v1/notify"
PROVIDER_NAME = "pluk_matrix_push"
KEY_FILE = "matrix_push.key"
# The app's ids in a pusher: PLUK Essai during the trial, PLUK Island after it.
APP_IDS = ("com.pluk.island.essai", "com.pluk.island")
MAX_DEVICES = 10

_ID = re.compile(r"^[!$][\x21-\x7e]{1,254}\Z")
_PUSHKEY = re.compile(r"^[A-Za-z0-9_-]{1,64}\Z")
_lock = threading.Lock()


def key_path(folder: Path) -> Path:
    return folder / KEY_FILE


def gateway_key(folder: Path) -> str:
    """The key the proxy adds to the server's calls, made once (48 random bytes), readable by this user only."""
    path = key_path(folder)
    with _lock:
        try:
            value = path.read_text(encoding="utf-8").strip()
            if len(value) >= 43:
                return value
        except OSError:
            pass
        folder.mkdir(parents=True, exist_ok=True)
        value = secrets.token_urlsafe(48)
        flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
        fd = os.open(str(path), flags, 0o600)
        try:
            os.write(fd, value.encode("utf-8"))
        finally:
            os.close(fd)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
        return value


def key_ok(folder: Path, given: str) -> bool:
    if not given:
        return False
    return hmac.compare_digest(gateway_key(folder).encode("utf-8"), given.encode("utf-8"))


def parse(body: Any) -> Optional[dict[str, Any]]:
    """The spec's notification, reduced to what we pass on: room, event, unread count, priority, the devices.

    None when it is not one. A call with counts only (the user read something elsewhere) has no room and no event."""
    if not isinstance(body, dict):
        return None
    n = body.get("notification")
    if not isinstance(n, dict):
        return None
    room = n.get("room_id")
    event = n.get("event_id")
    room = room if isinstance(room, str) and _ID.match(room) else None
    event = event if isinstance(event, str) and _ID.match(event) else None
    counts = n.get("counts") if isinstance(n.get("counts"), dict) else {}
    unread = counts.get("unread")
    unread = unread if isinstance(unread, int) and 0 <= unread < 1_000_000 else None
    prio = "low" if n.get("prio") == "low" else "high"
    devices = []
    for d in (n.get("devices") or [])[:MAX_DEVICES]:
        if not isinstance(d, dict):
            continue
        app, key = d.get("app_id"), d.get("pushkey")
        if app in APP_IDS and isinstance(key, str) and _PUSHKEY.match(key):
            devices.append(key)
    if not devices:
        return None
    return {"room": room, "event": event, "unread": unread, "prio": prio, "devices": devices}


def event_of(note: dict[str, Any], now: float, ident: str) -> dict[str, Any]:
    """The event sealed for the phone: ids and a count, nothing else."""
    out: dict[str, Any] = {"type": "matrix.message", "id": ident, "ts": int(now)}
    if note.get("room"):
        out["room"] = note["room"]
    if note.get("event"):
        out["event"] = note["event"]
    if note.get("unread") is not None:
        out["unread"] = note["unread"]
    if note.get("prio") == "low":
        out["quiet"] = True
    return out


def make_provider(folder: Path) -> Any:
    """Hermes' token-auth provider that recognises the gateway key, and nothing else (as pairing.py's)."""
    try:
        from hermes_cli.dashboard_auth.base import DashboardAuthProvider, TokenPrincipal
    except Exception:  # noqa: BLE001
        return None

    class GatewayProvider(DashboardAuthProvider):
        name = PROVIDER_NAME
        display_name = "PLUK Island Matrix push"
        supports_token = True
        supports_session = False
        interactive_login = False

        def start_login(self, *, redirect_uri: str) -> Any:
            raise NotImplementedError("the gateway has no login")

        def complete_login(self, *, code: str, state: str, code_verifier: str, redirect_uri: str) -> Any:
            raise NotImplementedError("the gateway has no login")

        def verify_session(self, *, access_token: str) -> Any:
            return None

        def refresh_session(self, *, refresh_token: str) -> Any:
            from hermes_cli.dashboard_auth.base import RefreshExpiredError

            raise RefreshExpiredError("not a gateway token")

        def revoke_session(self, *, refresh_token: str) -> None:
            return None

        def verify_token(self, *, token: str) -> Any:
            if key_ok(folder, token):
                return TokenPrincipal(principal="pluk-matrix-push", provider=PROVIDER_NAME, scopes=("pluk-matrix-push",))
            return None

    return GatewayProvider()


_registered = False


def register(folder: Path) -> bool:
    """Registers the provider and opens the notify route to it (once per process). False when Hermes lacks the seam."""
    global _registered
    if _registered:
        return True
    provider = make_provider(folder)
    if provider is None:
        return False
    try:
        from hermes_cli.dashboard_auth import registry, token_auth

        try:
            registry.register_provider(provider)
        except ValueError:
            pass
        token_auth.register_token_route(NOTIFY_PATH)
    except Exception:  # noqa: BLE001
        return False
    gateway_key(folder)  # made now, so the proxy's setup finds it
    _registered = True
    return True
