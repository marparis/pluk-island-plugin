"""From an event to the paired devices: sealed for each one, sent through Firebase.

A hook never waits for the network: it puts the event in a small queue that
one daemon thread empties (the pattern of hermes-conduit-notifier's client.py;
MIT, (c) 2026 Hermes Conduit contributors). The thread sleeps on the queue, so
an idle Hermes does no work for this plugin.
"""

from __future__ import annotations

import atexit
import logging
import os
import queue
import sys
import threading
import time
from typing import Any, Callable

from . import events, fcm, sealing, unasked
from . import store as store_module
from .store import Store, service_account

logger = logging.getLogger(__name__)

QUEUE_SIZE = 200
RETRY_PAUSES_S = (2.0, 8.0)
# How long Firebase keeps a message for a phone that is off. A request is worth nothing once Hermes gave up on it.
TTL_S = {events.APPROVAL: 3600, events.QUESTION: 3600, events.RESOLVED: 3600, events.TEST: 300, events.TODO: 3600, events.PROGRESS: 120, events.ENDED: 600, events.CALL: 120, events.SEEN: 3600, events.PHONE_ASK: 900, events.MATRIX: 3600, events.MATRIX_DRAFT: 24 * 3600}
DEFAULT_TTL_S = 24 * 3600
# An approval or a question lives as long as Hermes waits for it (approvals.timeout, 300 s by default; the clarify
# timeout, 90 s by default), read as Hermes reads them: a phone that comes back later is not shown a dead request.
# 0 or less: Hermes waits without end, so a day. A minute at the least. (The idea comes from Redde, goosehouse-llc/redde.)
MIN_WAIT_TTL_S = 60
UNLIMITED_WAIT_TTL_S = 24 * 3600

_queue: "queue.Queue[dict[str, Any] | None]" = queue.Queue(maxsize=QUEUE_SIZE)
_lock = threading.Lock()
_worker: threading.Thread | None = None
_worker_pid = 0
_seen: dict[str, None] = {}
_sender = fcm.Sender()


# What a muted chat no longer pushes; an approval, a question, their end and a call still go.
MUTED_KINDS = frozenset({events.REPLY, events.PROGRESS, events.ENDED, events.FAILED})


def deliver(event: dict[str, Any], *, store: Store | None = None, sender: fcm.Sender | None = None,
            only_device: str | None = None, pause: Callable[[float], None] = time.sleep,
            skip_device: str | None = None) -> dict[str, Any]:
    """Sends [event] to every paired device that wants it, now. Returns counts and the last error's words.
    [skip_device]: the device the event came from (a notification it cleared itself), which is not woken."""
    store = store or Store()
    sender = sender or _sender
    result: dict[str, Any] = {"sent": 0, "gone": 0, "failed": 0, "skipped": 0, "error": ""}
    if event.get("type") == events.RESOLVED and str(event.get("id") or "").startswith("resolved:"):
        # a wait Hermes says ended: the PC takes its notification off too (notifications_clear.py, GET /notifications/clears)
        from . import notifications_clear

        notifications_clear.note_resolved({"id": event.get("request_id"), "profile": event.get("profile"),
                                           "session_id": event.get("session_id")}, folder=store.folder)
    devices = store.devices()
    if only_device is not None:
        devices = {k: v for k, v in devices.items() if k == only_device}
    if skip_device is not None:
        devices = {k: v for k, v in devices.items() if k != skip_device}
    if not devices:
        return result
    # a muted chat: no reply, progress or failure on the phone (what waits for the user still goes)
    if event.get("type") in MUTED_KINDS and event.get("session_id") and store.is_muted(str(event.get("profile") or ""), str(event.get("session_id"))):
        result["skipped"] = len(devices)
        return result
    if not sealing.available():
        result.update(failed=len(devices), error="the cryptography library is missing")
        return result
    account = service_account()
    if account is None:
        result.update(failed=len(devices), error="service-account.json is missing or is not a service account key")
        store.note_delivery(False, result["error"])
        return result
    high = event.get("type") not in events.QUIET_KINDS and not event.get("quiet")
    # what an agent sends of itself, in quiet hours or past the day's limit: it goes hushed (unasked.py)
    if event.get("unasked"):
        try:
            if unasked.hushed(event, store.settings(), store.folder):
                event = {**event, "hush": True}
                high = False
        except Exception:  # noqa: BLE001 - when it cannot tell, the push goes as it is
            logger.debug("pluk_notify: could not count an unasked push", exc_info=True)
    ttl = ttl_of(str(event.get("type")))
    for device_id, device in devices.items():
        if not events.wants(device.get("kinds"), event):
            result["skipped"] += 1
            continue
        try:
            # version 2 (a key id and an issued-at time bound in) once the phone asked for it; version 1 for an older app
            version, kid, secret = store_module.sealing_key(device, time.time())
            data = sealing.seal2(secret, kid, device_id, event) if version == 2 else sealing.seal(secret, device_id, event)
        except Exception:  # noqa: BLE001 - a damaged entry must not stop the others
            result["failed"] += 1
            result["error"] = "a device's pairing is damaged; pair it again"
            continue
        outcome, error = _send_with_retries(sender, account, str(device.get("token") or ""), data, high, ttl, pause)
        if outcome == fcm.OK:
            result["sent"] += 1
        elif outcome == fcm.GONE:
            result["gone"] += 1
            store.forget_token(str(device.get("token") or ""))
        else:
            result["failed"] += 1
            result["error"] = error
    if result["sent"] or result["failed"]:
        store.note_delivery(result["failed"] == 0, result["error"])
    return result


def ttl_of(kind: str, config: dict[str, Any] | None = None) -> int:
    """How long Firebase keeps an event of [kind] for a phone that is off."""
    if kind in (events.APPROVAL, events.QUESTION):
        wait = waits(config).get(kind)
        if wait is not None:
            return UNLIMITED_WAIT_TTL_S if wait <= 0 else max(MIN_WAIT_TTL_S, min(wait, UNLIMITED_WAIT_TTL_S))
    return TTL_S.get(kind, DEFAULT_TTL_S)


def waits(config: dict[str, Any] | None = None) -> dict[str, int]:
    """How long Hermes waits for an approval and for a question's answer, from its config (none it cannot read)."""
    if config is None:
        try:
            from hermes_cli.config import load_config

            config = load_config() or {}
        except Exception:  # noqa: BLE001 - outside Hermes: the fixed lifetimes
            return {}
    out: dict[str, int] = {}
    approvals = config.get("approvals") if isinstance(config.get("approvals"), dict) else {}
    try:
        out[events.APPROVAL] = int(approvals.get("timeout", 300))
    except (TypeError, ValueError):
        out[events.APPROVAL] = 300
    try:
        from tools.clarify_gateway import resolve_clarify_timeout

        out[events.QUESTION] = int(resolve_clarify_timeout(config))
    except Exception:  # noqa: BLE001 - its rule, as tools/clarify_gateway.py writes it
        raw = (config.get("clarify") or {}).get("timeout") if isinstance(config.get("clarify"), dict) else None
        if raw is None:
            raw = (config.get("agent") or {}).get("clarify_timeout", 90) if isinstance(config.get("agent"), dict) else 90
        try:
            out[events.QUESTION] = int(raw)
        except (TypeError, ValueError):
            out[events.QUESTION] = 90
    return out


def _send_with_retries(sender: fcm.Sender, account: dict[str, Any], token: str, data: dict[str, str], high: bool, ttl: int,
                       pause: Callable[[float], None]) -> tuple[str, str]:
    for wait in (*RETRY_PAUSES_S, None):
        try:
            return sender.send(account, token, data, high=high, ttl_s=ttl), ""
        except fcm.FcmError as error:
            if not error.retry or wait is None:
                return "failed", str(error)
            pause(wait)
        except Exception as error:  # noqa: BLE001
            return "failed", type(error).__name__
    return "failed", "gave up"


def enqueue(event: dict[str, Any]) -> bool:
    """Queues [event] for the background thread. False when it was already queued, or the queue is full."""
    identifier = str(event.get("id") or "")
    with _lock:
        if identifier and identifier in _seen:
            return False
        if identifier:
            _seen[identifier] = None
            while len(_seen) > 500:
                del _seen[next(iter(_seen))]
        _start_locked()
    try:
        _queue.put_nowait(event)
        return True
    except queue.Full:
        logger.warning("pluk_notify: the delivery queue is full; a notification was dropped")
        return False


def _start_locked() -> None:
    global _worker, _worker_pid
    if _worker is not None and _worker.is_alive() and _worker_pid == os.getpid():
        return
    _worker_pid = os.getpid()
    _worker = threading.Thread(target=_run, name="pluk-notify-delivery", daemon=True)
    _worker.start()


def _note_call(event: dict[str, Any], result: dict[str, Any]) -> None:
    """A call's delivery, said in the log and kept for `status`: what Google accepted is not yet a phone that rang,
    but a call that Google never got is found here. Never a token or the call's words."""
    import json

    size = len(json.dumps(event, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
    logger.info("pluk_notify: call %s handed to Firebase: sent %d, failed %d, gone %d, skipped %d (%d bytes)%s",
                str(event.get("id") or "")[:16], result["sent"], result["failed"], result["gone"], result["skipped"], size,
                (": " + result["error"]) if result["error"] else "")
    try:
        Store().note_call_delivery(str(event.get("id") or ""), result)
    except Exception:  # noqa: BLE001
        pass


def _run() -> None:
    while True:
        event = _queue.get()
        if event is None:
            return
        try:
            result = deliver(event)
            if result["failed"]:
                logger.warning("pluk_notify: a notification was not delivered: %s", result["error"])
            if event.get("type") == events.CALL:
                _note_call(event, result)
        except Exception:  # noqa: BLE001 - the thread must outlive any one event
            logger.warning("pluk_notify: delivery failed", exc_info=True)
        # expired phone results go even when nobody reads them (phone_access.sweep; never throws)
        from . import phone_access

        phone_access.sweep()


def stop(timeout: float = 2.0) -> None:
    """Lets the thread finish what is queued, briefly, when the plugin unloads or Hermes exits."""
    global _worker
    with _lock:
        worker, _worker = _worker, None
    if worker is None or not worker.is_alive():
        return
    try:
        _queue.put_nowait(None)
    except queue.Full:
        return
    worker.join(timeout)


def _stop_at_exit() -> None:
    """The process ends: whichever copy of this module is loaded now lets its queue go out (see below)."""
    current = sys.modules.get(__name__)
    stopper = getattr(current, "stop", None)
    if callable(stopper):
        stopper()


# Once per process, never once per load: Hermes reloading its plugins imports this module again, and a callback
# registered by each copy would keep every old copy (its queue, its thread's state) in memory until the process ends
# (the leak Hermes Conduit fixed in its plugin). The one callback reads the module that is loaded when the process exits.
if not getattr(sys, "_pluk_notify_exit_registered", False):
    atexit.register(_stop_at_exit)
    sys._pluk_notify_exit_registered = True  # type: ignore[attr-defined]
