"""End-to-end sealing of a notification's content.

Method taken from hermes-conduit-notifier (MIT, (c) 2026 Hermes Conduit
contributors; its sealing.py and e2e.py): a per-device secret, a key derived
with HKDF-SHA256, the body sealed with ChaCha20-Poly1305, and associated data
that binds the envelope to its device. Reduced to what PLUK Island needs: the
secret is made here at pairing and handed to the app once, over the
Dashboard's own authenticated HTTPS connection, so it never passes through
Firebase. Google carries the envelope and cannot read it.

Version 2 (plugin 0.9.0) adds what Conduit for Android does in its push/NotificationE2E.kt (MIT, (c) 2026 Conduit
for Android contributors): a key id (kid) and an issued-at time (iat) bound in the associated data, a key that is
replaced every 7 days without the user doing anything (the new one is offered sealed with the current one, the phone
proves it holds it, the old one stays usable for a grace period), and a second direction, the phone's answers to its
agents, sealed with a key of their own (defence in depth: what crosses a proxy that ends TLS, or sits in a backup of
this plugin's files, is sealed; the keys sit next to the data on the same server, and Hermes' session history may keep
a tool result once the agent read it). The key ids are ours: "0" is the secret given at pairing, the others are random.
Version 1 is still made for a phone that never asked for version 2 (an older app), and still opened.

Pure functions; the only dependency is `cryptography`, which Hermes pins as a
core dependency. `available()` says whether it can be used.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import secrets
import time
from typing import Any

VERSION = "1"
SALT = b"pluk-notify-v1"
INFO_PUSH = b"pluk-notify-v1 push server-to-device"
AAD_TAG = b"pluk-notify/1"
NONCE_BYTES = 12
SECRET_BYTES = 32
KEY_BYTES = 32

# Version 2 (see above).
VERSION2 = "2"
SALT2 = b"pluk-notify-v2"
INFO_PUSH2 = b"pluk-notify-v2 push server-to-device"
INFO_ROTATE = b"pluk-notify-v2 rotate server-to-device"
INFO_CONFIRM = b"pluk-notify-v2 confirm device-to-server"
INFO_RESULT = b"pluk-notify-v2 result device-to-server"
AAD_TAG2 = b"pluk-notify/2"
FIRST_KID = "0"
KEY_MAX_AGE_S = 7 * 24 * 3600  # a key this old is replaced at the phone's next exchange
GRACE_S = 7 * 24 * 3600  # a replaced key still opens what was sealed with it, this long
MAX_AGE_S = 36 * 3600  # an envelope issued longer ago is refused (Firebase keeps a message a day at most)
MAX_SKEW_S = 3600  # an envelope from further in the future is refused too
MAX_RESULT_CHARS = 48 * 1024

KID = re.compile(r"^(0|[0-9a-f]{16})\Z")
_B64URL = re.compile(r"^[A-Za-z0-9_-]*\Z")
DEVICE_ID = re.compile(r"^[A-Za-z0-9_-]{16,64}\Z")


class SealError(Exception):
    """An envelope could not be built or opened."""


def available() -> bool:
    try:
        from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305  # noqa: F401
        from cryptography.hazmat.primitives.kdf.hkdf import HKDF  # noqa: F401
    except Exception:  # noqa: BLE001
        return False
    return True


def b64u(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def unb64u(value: Any) -> bytes:
    if not isinstance(value, str) or not _B64URL.match(value) or len(value) % 4 == 1:
        raise SealError("malformed base64url")
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def new_secret() -> str:
    return b64u(secrets.token_bytes(SECRET_BYTES))


def new_device_id() -> str:
    return b64u(secrets.token_bytes(16))


def push_key(secret: str, device_id: str) -> bytes:
    """The key notifications to one device are sealed with."""
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF

    raw = unb64u(secret)
    if len(raw) != SECRET_BYTES or not DEVICE_ID.match(device_id or ""):
        raise SealError("malformed pairing")
    info = INFO_PUSH + b"\n" + device_id.encode("ascii")
    return HKDF(algorithm=hashes.SHA256(), length=KEY_BYTES, salt=SALT, info=info).derive(raw)


def _aad(device_id: str) -> bytes:
    return AAD_TAG + b"\n" + device_id.encode("ascii")


def seal(secret: str, device_id: str, event: dict[str, Any], nonce: bytes | None = None) -> dict[str, str]:
    """The FCM data fields for [event]: only strings, as FCM wants them."""
    from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305

    nonce = nonce if nonce is not None else secrets.token_bytes(NONCE_BYTES)
    plaintext = json.dumps(event, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    ciphertext = ChaCha20Poly1305(push_key(secret, device_id)).encrypt(nonce, plaintext, _aad(device_id))
    return {"v": VERSION, "d": device_id, "n": b64u(nonce), "c": b64u(ciphertext)}


def open_sealed(secret: str, data: dict[str, Any]) -> dict[str, Any]:
    """What the app does on its side (core/NotifySeal.kt); here for the tests and `hermes pluk-notify`."""
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305

    if data.get("v") != VERSION:
        raise SealError("unknown version")
    device_id = data.get("d") or ""
    nonce = unb64u(data.get("n"))
    if len(nonce) != NONCE_BYTES:
        raise SealError("nonce must be 12 bytes")
    try:
        plaintext = ChaCha20Poly1305(push_key(secret, device_id)).decrypt(nonce, unb64u(data.get("c")), _aad(device_id))
    except InvalidTag:
        raise SealError("the envelope did not open with this device's key") from None
    value = json.loads(plaintext.decode("utf-8"))
    if not isinstance(value, dict):
        raise SealError("not an event")
    return value


# ------------------------------------------------------------ version 2: key ids, issued-at, rotation, the phone's answers


def new_kid() -> str:
    return secrets.token_hex(8)


def _key2(secret: str, device_id: str, info: bytes) -> bytes:
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF

    raw = unb64u(secret)
    if len(raw) != SECRET_BYTES or not DEVICE_ID.match(device_id or ""):
        raise SealError("malformed pairing")
    return HKDF(algorithm=hashes.SHA256(), length=KEY_BYTES, salt=SALT2, info=info + b"\n" + device_id.encode("ascii")).derive(raw)


def _aad2(*parts: str) -> bytes:
    return b"\n".join([AAD_TAG2, *(p.encode("ascii") for p in parts)])


def _fresh(iat: int, now: float) -> bool:
    return now - MAX_AGE_S <= iat <= now + MAX_SKEW_S


def _iat(value: Any) -> int:
    if not isinstance(value, str) or not value.isdigit() or len(value) > 12:
        raise SealError("malformed issued-at")
    return int(value)


def seal2(secret: str, kid: str, device_id: str, event: dict[str, Any], *, iat: int | None = None,
          nonce: bytes | None = None) -> dict[str, str]:
    """The FCM data fields for [event] in version 2: the key id and the issued-at time travel in clear (Google sees when a
    message leaves anyway) and are bound in the associated data. The event's kind stays inside."""
    from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305

    if not KID.match(kid or ""):
        raise SealError("malformed key id")
    issued = str(int(time.time()) if iat is None else int(iat))
    nonce = nonce if nonce is not None else secrets.token_bytes(NONCE_BYTES)
    plaintext = json.dumps(event, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    aad = _aad2("push", "d=" + device_id, "k=" + kid, "t=" + issued)
    ciphertext = ChaCha20Poly1305(_key2(secret, device_id, INFO_PUSH2)).encrypt(nonce, plaintext, aad)
    return {"v": VERSION2, "d": device_id, "k": kid, "t": issued, "n": b64u(nonce), "c": b64u(ciphertext)}


def open_sealed2(keys: dict[str, str], data: dict[str, Any], now: float | None = None) -> dict[str, Any]:
    """What the app does with a version 2 envelope ([keys]: kid -> secret, the ones it still holds); for the tests."""
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305

    if data.get("v") != VERSION2:
        raise SealError("unknown version")
    device_id, kid = str(data.get("d") or ""), str(data.get("k") or "")
    if kid not in keys:
        raise SealError("unknown key")
    issued = _iat(data.get("t"))
    if not _fresh(issued, time.time() if now is None else now):
        raise SealError("stale or from the future")
    nonce = unb64u(data.get("n"))
    if len(nonce) != NONCE_BYTES:
        raise SealError("nonce must be 12 bytes")
    aad = _aad2("push", "d=" + device_id, "k=" + kid, "t=" + str(issued))
    try:
        plaintext = ChaCha20Poly1305(_key2(keys[kid], device_id, INFO_PUSH2)).decrypt(nonce, unb64u(data.get("c")), aad)
    except InvalidTag:
        raise SealError("the envelope did not open with this key") from None
    value = json.loads(plaintext.decode("utf-8"))
    if not isinstance(value, dict):
        raise SealError("not an event")
    return value


def offer(current_secret: str, current_kid: str, device_id: str, next_kid: str, next_secret: str, *,
          iat: int | None = None, nonce: bytes | None = None) -> dict[str, str]:
    """The next key, sealed with the current one for the phone (only the phone can open it, whatever reads the HTTPS)."""
    from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305

    if not KID.match(current_kid or "") or not KID.match(next_kid or "") or next_kid == FIRST_KID:
        raise SealError("malformed key id")
    issued = str(int(time.time()) if iat is None else int(iat))
    nonce = nonce if nonce is not None else secrets.token_bytes(NONCE_BYTES)
    aad = _aad2("rotate", "d=" + device_id, "k=" + current_kid, "next=" + next_kid, "t=" + issued)
    sealed = ChaCha20Poly1305(_key2(current_secret, device_id, INFO_ROTATE)).encrypt(nonce, unb64u(next_secret), aad)
    return {"k": current_kid, "next": next_kid, "t": issued, "n": b64u(nonce), "c": b64u(sealed)}


def open_offer(current_secret: str, device_id: str, sealed: dict[str, Any]) -> str:
    """What the app does with an offer: the next secret. For the tests."""
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305

    aad = _aad2("rotate", "d=" + device_id, "k=" + str(sealed.get("k")), "next=" + str(sealed.get("next")), "t=" + str(sealed.get("t")))
    try:
        raw = ChaCha20Poly1305(_key2(current_secret, device_id, INFO_ROTATE)).decrypt(unb64u(sealed.get("n")), unb64u(sealed.get("c")), aad)
    except InvalidTag:
        raise SealError("the offer did not open") from None
    if len(raw) != SECRET_BYTES:
        raise SealError("not a key")
    return b64u(raw)


def proof(secret: str, device_id: str, kid: str, offered_at: str) -> str:
    """What the phone sends to show it holds the key [kid], bound to the offer's time [offered_at] (a MAC under a key of
    its own; the key never travels back)."""
    aad = _aad2("confirm", "d=" + device_id, "k=" + kid, "t=" + offered_at)
    return b64u(hmac.new(_key2(secret, device_id, INFO_CONFIRM), aad, hashlib.sha256).digest())


def proof_ok(secret: str, device_id: str, kid: str, offered_at: Any, given: Any, now: float) -> bool:
    """The proof matches, for an offer made at most a day ago (and not in the future)."""
    if not isinstance(given, str) or not isinstance(offered_at, str):
        return False
    try:
        issued = _iat(offered_at)
    except SealError:
        return False
    if not now - 24 * 3600 <= issued <= now + 60:
        return False
    return hmac.compare_digest(proof(secret, device_id, kid, offered_at), given)


def _result_aad(device_id: str, kid: str, request_id: str, operation: str, issued: str) -> bytes:
    return _aad2("result", "d=" + device_id, "k=" + kid, "req=" + request_id, "op=" + operation, "t=" + issued)


def seal_result(secret: str, kid: str, device_id: str, request_id: str, operation: str, value: Any, *,
                iat: int | None = None, nonce: bytes | None = None) -> dict[str, str]:
    """What the app does with a phone result (core/NotifySeal.kt); here for the tests."""
    from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305

    issued = str(int(time.time()) if iat is None else int(iat))
    nonce = nonce if nonce is not None else secrets.token_bytes(NONCE_BYTES)
    plaintext = json.dumps(value, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    sealed = ChaCha20Poly1305(_key2(secret, device_id, INFO_RESULT)).encrypt(nonce, plaintext, _result_aad(device_id, kid, request_id, operation, issued))
    return {"v": VERSION2, "k": kid, "t": issued, "n": b64u(nonce), "c": b64u(sealed)}


def check_result(sealed: Any) -> dict[str, str]:
    """A sealed result's shape, checked without opening it (it is opened only when the agent reads it)."""
    if not isinstance(sealed, dict) or set(sealed) != {"v", "k", "t", "n", "c"} or sealed.get("v") != VERSION2:
        raise SealError("not a sealed result")
    if not KID.match(str(sealed.get("k"))):
        raise SealError("malformed key id")
    _iat(sealed.get("t"))
    if len(unb64u(sealed.get("n"))) != NONCE_BYTES:
        raise SealError("nonce must be 12 bytes")
    body = sealed.get("c")
    if not isinstance(body, str) or not 22 <= len(body) <= MAX_RESULT_CHARS:
        raise SealError("sealed result too big or empty")
    unb64u(body)
    return {k: str(v) for k, v in sealed.items()}


def open_result(keys: dict[str, str], device_id: str, request_id: str, operation: str, sealed: dict[str, Any]) -> Any:
    """A phone result, opened in memory with the key it names ([keys]: kid -> secret, current and in grace)."""
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305

    checked = check_result(sealed)
    kid = checked["k"]
    if kid not in keys:
        raise SealError("unknown key")
    aad = _result_aad(device_id, kid, request_id, operation, checked["t"])
    try:
        plaintext = ChaCha20Poly1305(_key2(keys[kid], device_id, INFO_RESULT)).decrypt(unb64u(checked["n"]), unb64u(checked["c"]), aad)
    except InvalidTag:
        raise SealError("the result did not open") from None
    return json.loads(plaintext.decode("utf-8"))
