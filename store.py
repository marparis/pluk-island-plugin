"""What pluk-notify keeps on disk: the paired devices and what waits for the user.

One folder for the whole Hermes installation, `<hermes root>/pluk-notify/`,
whichever profile's process writes: every gateway (one per profile) and the
Dashboard read and write the same files, under one lock. The idea of a
waiting list kept by the hooks and read by a Dashboard route comes from
hermes-conduit-notifier (MIT, (c) 2026 Hermes Conduit contributors;
calls_store.py and dashboard/api/waiting.py).

The folder also holds the two files the user drops in:
  service-account.json   the Firebase service account key (secret; sends the pushes)
  google-services.json   the Firebase Android app's settings (public; handed to the app)
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Iterator

from . import events, sealing, unasked

FOLDER = "pluk-notify"
SERVICE_ACCOUNT = "service-account.json"
GOOGLE_SERVICES = "google-services.json"
DEVICES = "devices.json"
WAITING = "waiting.json"
STATUS = "status.json"
SETTINGS = "settings.json"
SEEN_FILE = "seen.json"
MUTES = "mutes.json"
# The last calls Hermes made, for the PC to ring too (GET /calls): only these few, never the chats' words.
CALLS = "calls.json"
MAX_CALLS = 20
# A call an agent asked for, waiting for the end of its turn. In the shared file, not in one copy's memory: a multiplex
# gateway serves several profiles in one process, each with its own copy of the plugin, and the turn's end may reach
# another copy than the tool did (before, the call was then forgotten and the turn ended with a plain reply).
PENDING_CALLS = "calls_pending.json"
PENDING_CALL_S = 2 * 3600
MAX_PENDING_CALLS = 100
MAX_MUTES = 500
MAX_CRON_ACT = 500
_JOB_ID = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")


def _job_ids(value: Any) -> list[str]:
    return [j for j in value if isinstance(j, str) and _JOB_ID.match(j)][-MAX_CRON_ACT:] if isinstance(value, list) else []
ANDROID_PACKAGE = "com.pluk.island"

MAX_DEVICES = 8
MAX_WAITING = 100
# A safety net only: a wait leaves the list when Hermes says it ended, or when the process that held it is gone.
WAITING_MAX_AGE_S = 24 * 3600.0
_TOKEN = re.compile(r"^[A-Za-z0-9_:\-.]{20,4096}\Z")


class StoreError(Exception):
    def __init__(self, code: str, message: str, status: int = 400):
        super().__init__(message)
        self.code = code
        self.status = status


def hermes_root() -> Path:
    """The Hermes installation's root home (not a profile's), so every profile shares one pairing."""
    override = os.environ.get("PLUK_NOTIFY_HOME", "").strip()
    if override:
        return Path(override)
    try:
        from hermes_constants import get_default_hermes_root

        return Path(get_default_hermes_root())
    except Exception:  # noqa: BLE001 - an older Hermes: one home
        pass
    try:
        from hermes_constants import get_hermes_home

        return Path(get_hermes_home())
    except Exception:  # noqa: BLE001 - no Hermes runtime (tests)
        return Path.home() / ".hermes"


def data_dir() -> Path:
    return hermes_root() / FOLDER


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None


def service_account() -> dict[str, Any] | None:
    """The Firebase service account key, or None when it is missing or not one."""
    value = _read_json(data_dir() / SERVICE_ACCOUNT)
    if not isinstance(value, dict):
        return None
    needed = ("project_id", "private_key", "client_email")
    if value.get("type") != "service_account" or not all(isinstance(value.get(k), str) and value[k] for k in needed):
        return None
    return value


def firebase_config() -> dict[str, str] | None:
    """The public settings the app starts Firebase with, read from google-services.json. None of them is a secret:
    they are in every APK built the usual way. Here they stay on the server and reach only the signed-in app."""
    value = _read_json(data_dir() / GOOGLE_SERVICES)
    if not isinstance(value, dict):
        return None
    info = value.get("project_info") if isinstance(value.get("project_info"), dict) else {}
    clients = [c for c in value.get("client", []) if isinstance(c, dict)] if isinstance(value.get("client"), list) else []

    def package(client: dict) -> str:
        client_info = client.get("client_info") if isinstance(client.get("client_info"), dict) else {}
        android = client_info.get("android_client_info") if isinstance(client_info.get("android_client_info"), dict) else {}
        return str(android.get("package_name") or "")

    client = next((c for c in clients if package(c) == ANDROID_PACKAGE), None)
    if client is None:
        return None
    keys = [k for k in client.get("api_key", []) if isinstance(k, dict)] if isinstance(client.get("api_key"), list) else []
    config = {
        "project_id": str(info.get("project_id") or ""),
        "sender_id": str(info.get("project_number") or ""),
        "application_id": str((client.get("client_info") or {}).get("mobilesdk_app_id") or ""),
        "api_key": str(keys[0].get("current_key") or "") if keys else "",
    }
    return config if all(config.values()) else None


@contextlib.contextmanager
def _exclusive(folder: Path) -> Iterator[None]:
    """One writer at a time across every Hermes process."""
    folder.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(folder, 0o700)
    handle = open(folder / ".lock", "a+b")
    try:
        if os.name == "nt":  # the development PC's tests; Hermes itself runs on Linux
            import msvcrt

            handle.seek(0)
            deadline = time.monotonic() + 10
            while True:
                try:
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    if time.monotonic() > deadline:
                        raise
                    time.sleep(0.02)
            try:
                yield
            finally:
                handle.seek(0)
                with contextlib.suppress(OSError):
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    finally:
        handle.close()


def _write_json(path: Path, value: Any) -> None:
    fd, temporary = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(value, handle, separators=(",", ":"), ensure_ascii=False)
        with contextlib.suppress(OSError):
            os.chmod(temporary, 0o600)
        os.replace(temporary, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temporary)
        raise


def _alive(pid: Any) -> bool:
    """Whether the process that noted a wait still runs. Unknown counts as alive."""
    if not isinstance(pid, int) or pid <= 0 or os.name == "nt":
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


def telegram_keys(value: Any) -> dict[str, Any] | None:
    """Telegram's application keys as kept ({"id": 12345, "hash": 32 hex characters}), or None when they are not that."""
    if not isinstance(value, dict):
        return None
    api_id, api_hash = value.get("id"), value.get("hash")
    if isinstance(api_id, bool) or not isinstance(api_id, int) or not 0 < api_id < 2**31:
        return None
    if not isinstance(api_hash, str) or len(api_hash) != 32 or any(c not in "0123456789abcdef" for c in api_hash.lower()):
        return None
    return {"id": api_id, "hash": api_hash.lower()}


MAX_KEYS = 4


def device_keys(device: dict[str, Any], now: float) -> list[dict[str, Any]]:
    """A device's keys, oldest first, the current one last; a replaced one is kept for sealing.GRACE_S. A device paired
    before version 2 has one key, its pairing secret, under the id "0"."""
    raw = device.get("keys")
    if not isinstance(raw, list):
        secret = device.get("secret")
        if not isinstance(secret, str) or not secret:
            return []
        return [{"kid": sealing.FIRST_KID, "secret": secret, "made": int(device.get("paired_at") or 0)}]
    out = []
    for key in raw:
        if not isinstance(key, dict) or not sealing.KID.match(str(key.get("kid"))) or not isinstance(key.get("secret"), str):
            continue
        retired = key.get("retired")
        if retired is not None and now - float(retired) > sealing.GRACE_S:
            continue
        out.append({k: key[k] for k in ("kid", "secret", "made", "retired") if k in key})
    return out[-MAX_KEYS:]


def sealing_key(device: dict[str, Any], now: float) -> tuple[int, str, str]:
    """(version, kid, secret) a message to [device] is sealed with: version 2 once the device asked for it."""
    keys = device_keys(device, now)
    if device.get("seal") == 2 and keys:
        return 2, keys[-1]["kid"], keys[-1]["secret"]
    return 1, sealing.FIRST_KID, str(device.get("secret") or "")


class Store:
    def __init__(self, folder: Path | None = None):
        self.folder = Path(folder) if folder is not None else data_dir()

    def _update(self, name: str, key: str, change: Callable[[dict[str, Any]], Any]) -> Any:
        with _exclusive(self.folder):
            path = self.folder / name
            value = _read_json(path)
            table = value.get(key) if isinstance(value, dict) and isinstance(value.get(key), dict) else {}
            before = json.dumps(table, sort_keys=True)
            result = change(table)
            if json.dumps(table, sort_keys=True) != before:
                _write_json(path, {key: table})
            return result

    def _read_checked(self, name: str, key: str) -> dict[str, Any]:
        """As ``_read``, for a guard's check: a missing file is an empty table, but one that is there and can't be
        read (a write half done, a disk error) raises StoreError instead of passing for empty, so the guard fails
        closed. Asked again once after a short pause: a file being replaced is unreadable for a moment."""
        path = self.folder / name
        for attempt in range(2):
            try:
                value = json.loads(path.read_text(encoding="utf-8-sig"))
            except FileNotFoundError:
                return {}
            except (OSError, ValueError):
                if attempt == 0:
                    time.sleep(0.05)
                    continue
                raise StoreError("unreadable", f"{name} could not be read", 503) from None
            table = value.get(key) if isinstance(value, dict) else None
            return table if isinstance(table, dict) else {}
        return {}

    def _read(self, name: str, key: str) -> dict[str, Any]:
        value = _read_json(self.folder / name)
        table = value.get(key) if isinstance(value, dict) else None
        return table if isinstance(table, dict) else {}

    # ------------------------------------------------------------ devices

    def devices(self) -> dict[str, dict[str, Any]]:
        return {k: v for k, v in self._read(DEVICES, "devices").items() if isinstance(v, dict)}

    def pair(self, token: Any, name: Any = "", kinds: Any = None, device_id: Any = None) -> tuple[str, str | None]:
        """Adds a device, or brings one up to date (its FCM token changes now and then). Returns its id, and its
        secret when it is new: a device that already has one never gets it sent again."""
        if not isinstance(token, str) or not _TOKEN.match(token):
            raise StoreError("bad_token", "That is not a Firebase registration token")
        chosen = [k for k in kinds if k in events.OPTIONAL_KINDS] if isinstance(kinds, list) else list(events.OPTIONAL_KINDS)
        label = events.clean(name, 60) or "Android"

        def change(devices: dict[str, Any]) -> tuple[str, str | None]:
            known = devices.get(device_id) if isinstance(device_id, str) else None
            if isinstance(known, dict):
                known.update({"token": token, "name": label, "kinds": chosen, "seen_at": int(time.time())})
                for other in [k for k, v in devices.items() if k != device_id and isinstance(v, dict) and v.get("token") == token]:
                    del devices[other]
                return device_id, None
            # The same phone pairing again (its app data was cleared): its old entry goes.
            for other in [k for k, v in devices.items() if isinstance(v, dict) and v.get("token") == token]:
                del devices[other]
            if len(devices) >= MAX_DEVICES:
                raise StoreError("too_many", "Too many devices are paired; remove one with `hermes pluk-notify forget`", 409)
            new_id, secret = sealing.new_device_id(), sealing.new_secret()
            now = int(time.time())
            devices[new_id] = {"token": token, "secret": secret, "name": label, "kinds": chosen, "paired_at": now, "seen_at": now}
            return new_id, secret

        return self._update(DEVICES, "devices", change)

    # ------------------------------------------------------------ the keys a device's messages are sealed with

    # Rotation after Conduit for Android (push/NotificationE2E.kt and PushService.rotateE2EKey; MIT, (c) 2026 Conduit for
    # Android contributors), done our way: the server makes the next key and offers it sealed with the current one when
    # the phone next opens the app (POST /rotate); it is used only once the phone proved it holds it.

    def keys_of(self, device_id: str, now: float | None = None) -> dict[str, str]:
        """kid -> secret: what [device_id]'s answers may be sealed with (the current key and those still in grace)."""
        device = self.devices().get(device_id)
        if not isinstance(device, dict):
            return {}
        return {k["kid"]: k["secret"] for k in device_keys(device, time.time() if now is None else now)}

    def rotate(self, device_id: Any, have: Any, confirm: Any = None, proof: Any = None, now: float | None = None,
               offered_at: Any = None) -> dict[str, Any]:
        """The phone's side of the exchange. [have]: the key ids it holds. [confirm], [proof] and [offered_at] (the offer's
        `t`): it opened the offered key. The reply says the server's clock (`now`), for a phone whose clock is off.
        Marks the device as speaking version 2; offers the next key when the current one is KEY_MAX_AGE_S old."""
        if not isinstance(device_id, str) or not sealing.DEVICE_ID.match(device_id):
            raise StoreError("unknown_device", "This device is not paired", 404)
        held = {k for k in have if isinstance(k, str) and sealing.KID.match(k)} if isinstance(have, list) else set()
        moment = time.time() if now is None else now

        def change(devices: dict[str, Any]) -> dict[str, Any]:
            device = devices.get(device_id)
            if not isinstance(device, dict):
                raise StoreError("unknown_device", "This device is not paired", 404)
            keys = device_keys(device, moment)
            if not keys:
                raise StoreError("damaged", "This device's pairing is damaged; pair it again", 409)
            current = keys[-1]
            pending = device.get("next") if isinstance(device.get("next"), dict) else None
            if confirm is not None and confirm != current["kid"]:
                if (pending is None or confirm != pending.get("kid")
                        or not sealing.proof_ok(str(pending.get("secret")), device_id, str(confirm), offered_at, proof, moment)):
                    raise StoreError("bad_proof", "That key was not offered to this device", 409)
                current["retired"] = int(moment)
                current = {"kid": pending["kid"], "secret": pending["secret"], "made": int(moment)}
                keys.append(current)
                device.pop("next", None)
                pending = None
            if current["kid"] not in held:
                raise StoreError("out_of_step", "This device no longer holds its key; pair it again", 409)
            device["keys"] = keys
            device["secret"] = current["secret"]  # what an older plugin, put back, would seal with
            device["seal"] = 2
            reply: dict[str, Any] = {"ok": True, "seal": 2, "kid": current["kid"], "now": int(moment)}
            if moment - float(current.get("made") or 0) >= sealing.KEY_MAX_AGE_S:
                if pending is None or not sealing.KID.match(str(pending.get("kid"))):
                    pending = {"kid": sealing.new_kid(), "secret": sealing.new_secret(), "made": int(moment)}
                    device["next"] = pending
                reply["offer"] = sealing.offer(current["secret"], current["kid"], device_id, pending["kid"], pending["secret"], iat=int(moment))
            return reply

        return self._update(DEVICES, "devices", change)

    def unpair(self, device_id: Any) -> bool:
        return bool(self._update(DEVICES, "devices", lambda d: d.pop(device_id, None) is not None if isinstance(device_id, str) else False))

    def forget_token(self, token: str) -> None:
        """Firebase said this token is gone (the app was uninstalled, or its data cleared)."""
        def change(devices: dict[str, Any]) -> None:
            for key in [k for k, v in devices.items() if isinstance(v, dict) and v.get("token") == token]:
                del devices[key]

        self._update(DEVICES, "devices", change)

    # ------------------------------------------------------------ what waits

    def note_waiting(self, entry: dict[str, Any]) -> None:
        def change(waiting: dict[str, Any]) -> None:
            self._prune(waiting)
            waiting[entry["id"]] = {**entry, "created": time.time(), "pid": os.getpid()}
            while len(waiting) > MAX_WAITING:
                del waiting[min(waiting, key=lambda k: waiting[k].get("created", 0))]

        self._update(WAITING, "waiting", change)

    def link_waiting(self, entry_id: str, human_id: str) -> bool:
        """Notes Hermes' own id for a wait, so its end (which names only that id) finds it."""
        def change(waiting: dict[str, Any]) -> bool:
            entry = waiting.get(entry_id)
            if not isinstance(entry, dict):
                return False
            entry["human_id"] = human_id
            return True

        return bool(self._update(WAITING, "waiting", change))

    def find_waiting(self, *, session_key: str, kind: str, unlinked: bool = False, within: float | None = None) -> str | None:
        """The newest wait of a session, for the two hooks that describe one approval to find each other."""
        now = time.time()
        best: tuple[float, str] | None = None
        for key, entry in self._read(WAITING, "waiting").items():
            if not isinstance(entry, dict) or entry.get("kind") != kind or entry.get("session_key") != session_key:
                continue
            if unlinked and entry.get("human_id"):
                continue
            created = float(entry.get("created") or 0)
            if within is not None and now - created > within:
                continue
            if best is None or created > best[0]:
                best = (created, key)
        return best[1] if best else None

    def resolve_waiting(self, *, entry_id: str = "", human_id: str = "", session_key: str = "", kind: str = "",
                        unlinked: bool = False) -> dict[str, Any] | None:
        """Takes one wait off the list: by its id, by Hermes' id, else the oldest of the session ([unlinked]: only
        one Hermes gave no id of its own for). Returns it."""
        def change(waiting: dict[str, Any]) -> dict[str, Any] | None:
            key = entry_id if entry_id in waiting else ""
            if not key and human_id:
                key = next((k for k, v in waiting.items() if isinstance(v, dict) and v.get("human_id") == human_id), "")
            if not key and session_key and not human_id and not entry_id:
                matches = [k for k, v in waiting.items()
                           if isinstance(v, dict) and v.get("session_key") == session_key and (not kind or v.get("kind") == kind)
                           and not (unlinked and v.get("human_id"))]
                key = min(matches, key=lambda k: waiting[k].get("created", 0)) if matches else ""
            return waiting.pop(key, None) if key else None

        return self._update(WAITING, "waiting", change)

    def get_waiting(self, entry_id: Any) -> dict[str, Any] | None:
        entry = self._read(WAITING, "waiting").get(entry_id) if isinstance(entry_id, str) else None
        return dict(entry) if isinstance(entry, dict) else None

    @staticmethod
    def _prune(waiting: dict[str, Any]) -> None:
        now = time.time()
        for key in [k for k, v in waiting.items()
                    if not isinstance(v, dict) or now - float(v.get("created") or 0) > WAITING_MAX_AGE_S or not _alive(v.get("pid"))]:
            del waiting[key]

    def waiting_list(self) -> list[dict[str, Any]]:
        def change(waiting: dict[str, Any]) -> list[dict[str, Any]]:
            self._prune(waiting)
            rows = sorted(waiting.values(), key=lambda v: v.get("created", 0))
            return [{k: v for k, v in row.items() if k not in ("pid", "human_id")} for row in rows]

        return self._update(WAITING, "waiting", change)

    # ------------------------------------------------------------ settings the user changes from the app

    def settings(self) -> dict[str, Any]:
        value = _read_json(self.folder / SETTINGS)
        value = value if isinstance(value, dict) else {}
        return {"calls": value.get("calls") is True, "ask_handoff": value.get("ask_handoff") is True,
                "last_call_at": float(value.get("last_call_at") or 0),
                "telegram": telegram_keys(value.get("telegram")), "cron_act": _job_ids(value.get("cron_act")),
                # what agents send of themselves (unasked.py), the reminder before each event (event_reminders.py),
                # the calls of the day, and the user's time zone (the app's), for all of these
                "daily_limit": unasked.limit_of(value.get("daily_limit")), "quiet": unasked.quiet_of(value.get("quiet")),
                "event_reminders": value.get("event_reminders") is True,
                # a scheduled job filed in Hermes' Inbox still tells the phone, unless the user turned that off (0.13.1)
                "inbox_push": value.get("inbox_push") is not False, "zone": unasked.zone_of(value.get("zone")),
                "calls_day": str(value.get("calls_day") or ""), "calls_count": int(value.get("calls_count") or 0),
                # the scheduled jobs that are watches (watches.py), and the agents not allowed to ring
                "watches": _job_ids(value.get("watches")),
                "calls_off": [p for p in value.get("calls_off") if isinstance(p, str) and events.profile_name(p) == p][:50]
                if isinstance(value.get("calls_off"), list) else [],
                # the agents that do not follow their missions by themselves (missions.py; every agent does at first)
                "follow_off": [p for p in value.get("follow_off") if isinstance(p, str) and events.profile_name(p) == p][:50]
                if isinstance(value.get("follow_off"), list) else []}

    def cron_act(self) -> set[str]:
        """The scheduled jobs delivered to a Bot Chat that the bot acts on (a turn); any other just shows its report
        there (cron_bot_chat.py, after Hermes Conduit's; MIT)."""
        return set(self.settings()["cron_act"])

    def set_cron_act(self, job_id: Any, act: bool) -> None:
        if not isinstance(job_id, str) or not _JOB_ID.match(job_id):
            raise StoreError("bad_job", "A scheduled job is named by its id.")
        with _exclusive(self.folder):
            current = [j for j in self.settings()["cron_act"] if j != job_id]
            if act:
                current.append(job_id)
            _write_json(self.folder / SETTINGS, {**self.settings(), "cron_act": current[-MAX_CRON_ACT:]})

    def set_watch(self, job_id: Any, watch: bool) -> None:
        """Whether a scheduled job is a watch: it slows down, then pauses, when it keeps finding nothing (watches.py)."""
        if not isinstance(job_id, str) or not _JOB_ID.match(job_id):
            raise StoreError("bad_job", "A scheduled job is named by its id.")
        with _exclusive(self.folder):
            current = [j for j in self.settings()["watches"] if j != job_id]
            if watch:
                current.append(job_id)
            _write_json(self.folder / SETTINGS, {**self.settings(), "watches": current[-MAX_CRON_ACT:]})

    def set_calls_off(self, profiles: Any) -> None:
        """The agents that may not ring the user, even with calls on."""
        if not isinstance(profiles, list) or any(not isinstance(p, str) or events.profile_name(p) != p for p in profiles):
            raise StoreError("bad_profiles", "`calls_off` is a list of agents' profiles.")
        self._write_settings(calls_off=sorted(set(profiles))[:50])

    def set_follow_off(self, profiles: Any) -> None:
        """The agents that do not follow their missions by themselves (missions.py)."""
        if not isinstance(profiles, list) or any(not isinstance(p, str) or events.profile_name(p) != p for p in profiles):
            raise StoreError("bad_profiles", "`follow_off` is a list of agents' profiles.")
        self._write_settings(follow_off=sorted(set(profiles))[:50])

    def set_telegram(self, keys: Any) -> dict[str, Any]:
        """Keeps the user's Telegram application keys, so each of their devices gets them without typing or scanning."""
        clean = telegram_keys(keys)
        if clean is None:
            raise StoreError("bad_keys", "Telegram's keys are a number (api_id) and 32 hexadecimal characters (api_hash).")
        self._write_settings(telegram=clean)
        return clean

    def set_calls(self, enabled: bool) -> None:
        self._write_settings(calls=bool(enabled))

    def set_quiet(self, daily_limit: Any = None, quiet: Any = None, event_reminders: Any = None, zone: Any = None,
                  inbox_push: Any = None) -> None:
        """The user's quiet hours, daily limit of unasked pushes, event reminders and time zone (None: unchanged)."""
        changes: dict[str, Any] = {}
        if daily_limit is not None:
            if unasked.limit_of(daily_limit) != daily_limit:
                raise StoreError("bad_limit", "The daily limit is one of 0, 3, 5, 10, 20.")
            changes["daily_limit"] = daily_limit
        if quiet is not None:
            if quiet != [] and not unasked.quiet_of(quiet):
                raise StoreError("bad_quiet", "Quiet hours are [\"HH:MM\", \"HH:MM\"], or [] for none.")
            changes["quiet"] = unasked.quiet_of(quiet)
        if event_reminders is not None:
            changes["event_reminders"] = event_reminders is True
        if inbox_push is not None:
            changes["inbox_push"] = inbox_push is True
        if zone is not None and unasked.zone_of(zone):
            changes["zone"] = zone
        if changes:
            self._write_settings(**changes)

    def count_call(self, when: float) -> int:
        """One more call today (the user's day); how many there were with it."""
        with _exclusive(self.folder):
            settings = self.settings()
            day = unasked._local(when, settings["zone"]).strftime("%Y-%m-%d")
            count = (settings["calls_count"] if settings["calls_day"] == day else 0) + 1
            _write_json(self.folder / SETTINGS, {**settings, "calls_day": day, "calls_count": count})
        return count

    def last_call(self, profile: str | None = None) -> dict[str, Any] | None:
        """The newest call (of [profile] when given): {at, id, profile, answered?}."""
        value = _read_json(self.folder / CALLS)
        rows = [r for r in (value if isinstance(value, list) else []) if isinstance(r, dict)]
        if profile is not None:
            rows = [r for r in rows if r.get("profile") == profile]
        return rows[-1] if rows else None

    def call_answered(self, call_id: Any) -> bool:
        """The user picked up this call (the phone or the PC says so): the next one may come sooner."""
        if not isinstance(call_id, str) or not call_id or len(call_id) > 120:
            return False
        with _exclusive(self.folder):
            value = _read_json(self.folder / CALLS)
            rows = [r for r in (value if isinstance(value, list) else []) if isinstance(r, dict)]
            hit = False
            for r in rows:
                if r.get("id") == call_id:
                    r["answered"] = True
                    hit = True
            if hit:
                _write_json(self.folder / CALLS, rows)
        return hit

    def note_seen(self, profile: str, session_id: str, when: float | None = None) -> None:
        """A conversation read on one device (for the PC: GET /seen). The last 50, for a day."""
        stamp = time.time() if when is None else when
        with _exclusive(self.folder):
            value = _read_json(self.folder / SEEN_FILE)
            rows = [r for r in (value if isinstance(value, list) else []) if isinstance(r, dict) and stamp - float(r.get("at") or 0) < 86400]
            rows.append({"at": stamp, "profile": events.profile_name(profile), "session_id": str(session_id)[:512]})
            _write_json(self.folder / SEEN_FILE, rows[-50:])

    def seen_after(self, after: float) -> list[dict[str, Any]]:
        value = _read_json(self.folder / SEEN_FILE)
        rows = [r for r in (value if isinstance(value, list) else []) if isinstance(r, dict)]
        return [r for r in rows if float(r.get("at") or 0) > after]

    def calls_today(self, when: float) -> int:
        settings = self.settings()
        return settings["calls_count"] if settings["calls_day"] == unasked._local(when, settings["zone"]).strftime("%Y-%m-%d") else 0

    def set_ask_handoff(self, enabled: bool) -> None:
        """Whether a bot asks the user before it hands work to another bot (handoffs.py)."""
        self._write_settings(ask_handoff=bool(enabled))

    def note_call(self, when: float, call: dict[str, Any] | None = None) -> None:
        """A call rang: when (for the gap between two), and what it was (for the PC, which rings it too)."""
        self._write_settings(last_call_at=float(when))
        if call is None:
            return
        with _exclusive(self.folder):
            value = _read_json(self.folder / CALLS)
            rows = [r for r in (value if isinstance(value, list) else []) if isinstance(r, dict)]
            rows.append({"at": float(when), **{k: str(call.get(k) or "")[:300] for k in ("id", "profile", "session_id", "title", "reason")}})
            _write_json(self.folder / CALLS, rows[-MAX_CALLS:])

    def note_call_delivery(self, call_id: Any, result: dict[str, Any]) -> None:
        """What Google answered for a call (counts and the error's words, never a token): `status` shows it, to tell a
        call that never left the server from one the phone did not ring."""
        if not isinstance(call_id, str) or not call_id:
            return
        with contextlib.suppress(OSError):
            with _exclusive(self.folder):
                value = _read_json(self.folder / CALLS)
                rows = [r for r in (value if isinstance(value, list) else []) if isinstance(r, dict)]
                for r in rows:
                    if r.get("id") == call_id:
                        r["fcm"] = {k: int(result.get(k) or 0) for k in ("sent", "failed", "gone", "skipped")}
                        r["fcm"]["error"] = events.clean(str(result.get("error") or ""), 200)
                _write_json(self.folder / CALLS, rows)

    def asked_calls(self, when: float) -> int:
        """How many asked calls wait for their turn's end now."""
        table = self._read(PENDING_CALLS, "calls")
        return sum(1 for v in table.values() if isinstance(v, dict) and when - float(v.get("at") or 0) <= PENDING_CALL_S)

    def keep_asked_call(self, session_id: str, profile: str, reason: str, when: float) -> None:
        """pluk_call_user was accepted: the call waits for its turn's end, whichever copy of the plugin hears it."""
        def change(table: dict[str, Any]) -> None:
            for key in [k for k, v in table.items() if not isinstance(v, dict) or when - float(v.get("at") or 0) > PENDING_CALL_S]:
                del table[key]
            table[str(session_id)[:512]] = {"at": float(when), "profile": events.profile_name(profile), "reason": str(reason)[:300]}
            for key in sorted(table, key=lambda k: table[k]["at"])[:-MAX_PENDING_CALLS]:
                del table[key]

        self._update(PENDING_CALLS, "calls", change)

    def take_asked_call(self, session_id: str, when: float) -> dict[str, Any] | None:
        """The call waiting for this session's turn, taken once (two copies hearing the same end ring once). None when
        there is none, or when it waited too long (a turn that never ended)."""
        def change(table: dict[str, Any]) -> dict[str, Any] | None:
            call = table.pop(str(session_id)[:512], None)
            if not isinstance(call, dict) or when - float(call.get("at") or 0) > PENDING_CALL_S:
                return None
            return call

        return self._update(PENDING_CALLS, "calls", change)

    def calls_after(self, after: float) -> list[dict[str, Any]]:
        """The calls made after [after] (seconds since 1970), oldest first."""
        value = _read_json(self.folder / CALLS)
        rows = [r for r in (value if isinstance(value, list) else []) if isinstance(r, dict)]
        return [r for r in rows if isinstance(r.get("at"), (int, float)) and r["at"] > after]

    def _write_settings(self, **changes: Any) -> None:
        with _exclusive(self.folder):
            _write_json(self.folder / SETTINGS, {**self.settings(), **changes})

    # ------------------------------------------------------------ muted chats
    # A chat muted for a while, or until unmuted (Conduit's muted chats, hermes-conduit-notifier
    # /notifications/muted-chats; MIT, (c) 2026 Hermes Conduit contributors): its replies, progress and failures are
    # not pushed. What waits for the user (an approval, a question) still is: an agent is blocked on it.

    @staticmethod
    def _mute_key(profile: str, session_id: str) -> str:
        return f"{events.profile_name(profile)}\u0000{str(session_id)[:512]}"

    def mutes(self, now: float | None = None) -> dict[str, float]:
        """Every muted chat, "profile\\0session" -> until (0: until unmuted); the ended ones left out."""
        value = _read_json(self.folder / MUTES)
        moment = time.time() if now is None else now
        out: dict[str, float] = {}
        for key, until in (value.items() if isinstance(value, dict) else []):
            if isinstance(key, str) and isinstance(until, (int, float)) and not isinstance(until, bool) and (until == 0 or until > moment):
                out[key] = float(until)
        return out

    def set_mute(self, profile: str, session_id: str, until: float | None) -> None:
        """Mutes a chat until [until] (0: until unmuted), or unmutes it (None)."""
        if not isinstance(session_id, str) or not session_id.strip() or len(session_id) > 512:
            raise StoreError("bad_session", "A chat is named by its session id.")
        with _exclusive(self.folder):
            current = self.mutes()
            key = self._mute_key(profile, session_id)
            if until is None:
                current.pop(key, None)
            else:
                current[key] = float(until)
                while len(current) > MAX_MUTES:
                    del current[next(iter(current))]
            _write_json(self.folder / MUTES, current)

    def is_muted(self, profile: str, session_id: str, now: float | None = None) -> bool:
        return bool(session_id) and self._mute_key(profile, session_id) in self.mutes(now)

    # ------------------------------------------------------------ last delivery

    def note_delivery(self, ok: bool, error: str = "") -> None:
        """How the last push went, for `hermes pluk-notify status` and the app's settings. Never a token or a text."""
        with contextlib.suppress(OSError):
            with _exclusive(self.folder):
                _write_json(self.folder / STATUS, {"ok": bool(ok), "error": events.clean(error, 200), "at": int(time.time())})

    def last_delivery(self) -> dict[str, Any] | None:
        value = _read_json(self.folder / STATUS)
        return value if isinstance(value, dict) else None
