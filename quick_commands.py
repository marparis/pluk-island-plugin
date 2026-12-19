"""The watch's quick commands (docs/PLAN_VEILLE_2026-12-19.md, lot 6): short phrases the user makes in the app, each doing
one fixed thing on this host without any model, in a few seconds at most.

One list per host, in the plugin's folder (quick_commands.json, under the store's lock). A command is
{id, phrase, kind, target}; the kinds:

    http_get       calls the address the user typed (http or https only) and answers with its status and a short line
                   of what came back; {"url"}
    wake_on_lan    sends a Wake-on-LAN magic packet; {"mac", "broadcast"?, "port"?}
    server_status  this host's uptime, load, free disk and whether the Hermes gateway runs (local checks only); {}

Commands are made, changed and removed only through the Dashboard routes the app calls (quick_commands_api.py): no agent
tool makes one, so nothing read in a mail or a page can become a command. Nothing here runs a shell or any text as code.
A run never takes longer than RUN_TIMEOUT_S. The log names a command's id, kind and outcome, never its address (a query
string may hold a key).
"""

from __future__ import annotations

import concurrent.futures
import ipaddress
import logging
import os
import re
import shutil
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any

logger = logging.getLogger("hermes.plugins.pluk_notify")

FILE = "quick_commands.json"
KEY = "commands"
KINDS = ("http_get", "wake_on_lan", "server_status")
MAX_COMMANDS = 40
MAX_PHRASE = 60
MAX_URL = 1000
RUN_TIMEOUT_S = 5.0
# What an address answers is read this far, then cut.
MAX_READ = 4096
MAX_LINE = 120

_ID = re.compile(r"^[0-9a-f]{12}$")
_MAC = re.compile(r"^[0-9A-Fa-f]{2}([:-]?)[0-9A-Fa-f]{2}(\1[0-9A-Fa-f]{2}){4}$")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_pool = concurrent.futures.ThreadPoolExecutor(max_workers=4, thread_name_prefix="pluk-quick")


class CommandError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def _folder(folder: Path | None) -> Path:
    if folder is not None:
        return Path(folder)
    from .store import data_dir

    return data_dir()


def _update(folder: Path | None, change):
    from .store import Store

    return Store(_folder(folder))._update(FILE, KEY, change)  # noqa: SLF001


# ------------------------------------------------------------ checking what the app sends

def _phrase(value: Any) -> str:
    if not isinstance(value, str):
        raise CommandError("`phrase` must be words")
    text = re.sub(r"\s+", " ", _CONTROL.sub(" ", value)).strip()[:MAX_PHRASE]
    if not text:
        raise CommandError("`phrase` is empty")
    return text


def _url(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise CommandError("`url` is missing")
    url = value.strip()
    if len(url) > MAX_URL or _CONTROL.search(url) or " " in url:
        raise CommandError("`url` is not an address")
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise CommandError("`url` must start with http:// or https://")
    return url


def _mac(value: Any) -> str:
    if not isinstance(value, str) or not _MAC.match(value.strip()):
        raise CommandError("`mac` must be six pairs of hex digits, like AA:BB:CC:DD:EE:FF")
    digits = re.sub(r"[^0-9A-Fa-f]", "", value)
    return ":".join(digits[i:i + 2] for i in range(0, 12, 2)).upper()


def _broadcast(value: Any) -> str | None:
    if value is None or value == "":
        return None
    try:
        address = ipaddress.IPv4Address(str(value).strip())
    except (ValueError, ipaddress.AddressValueError):
        raise CommandError("`broadcast` must be an IPv4 address, like 192.168.1.255") from None
    return str(address)


def _port(value: Any) -> int:
    if value is None or value == "":
        return 9
    if isinstance(value, bool) or not isinstance(value, (int, str)) or not str(value).isdigit() or not 1 <= int(value) <= 65535:
        raise CommandError("`port` must be 1-65535")
    return int(value)


def check(kind: Any, target: Any) -> dict[str, Any]:
    """A command's kind and target as kept, or CommandError."""
    if kind not in KINDS:
        raise CommandError("`kind` must be one of " + ", ".join(KINDS))
    given = target if isinstance(target, dict) else {}
    if kind == "http_get":
        return {"url": _url(given.get("url"))}
    if kind == "wake_on_lan":
        out: dict[str, Any] = {"mac": _mac(given.get("mac")), "port": _port(given.get("port"))}
        broadcast = _broadcast(given.get("broadcast"))
        if broadcast:
            out["broadcast"] = broadcast
        return out
    return {}


def shown(command: dict[str, Any]) -> dict[str, Any]:
    return {"id": command["id"], "phrase": command["phrase"], "kind": command["kind"], "target": dict(command.get("target") or {})}


def _rows(table: dict[str, Any]) -> list[dict[str, Any]]:
    rows = [v for v in table.values() if isinstance(v, dict) and _ID.match(str(v.get("id", ""))) and v.get("kind") in KINDS]
    return sorted(rows, key=lambda c: (c.get("created") or 0, c["id"]))


# ------------------------------------------------------------ the list

def items(folder: Path | None = None) -> list[dict[str, Any]]:
    return [shown(c) for c in _update(folder, lambda table: [dict(v) for v in _rows(table)])]


def add(phrase: Any, kind: Any, target: Any = None, folder: Path | None = None, now: float | None = None) -> dict[str, Any]:
    clean = _phrase(phrase)
    kept = check(kind, target)
    stamp = time.time() if now is None else now

    def change(table: dict[str, Any]) -> dict[str, Any]:
        if len(_rows(table)) >= MAX_COMMANDS:
            raise CommandError("the list is full", 409)
        ident = uuid.uuid4().hex[:12]
        command = {"id": ident, "phrase": clean, "kind": kind, "target": kept, "created": stamp, "by": "app"}
        table[ident] = command
        return shown(command)

    return _update(folder, change)


def change(ident: Any, *, phrase: Any = None, kind: Any = None, target: Any = None, folder: Path | None = None) -> dict[str, Any]:
    if not isinstance(ident, str) or not _ID.match(ident):
        raise CommandError("no such command", 404)
    clean = _phrase(phrase) if phrase is not None else None

    def edit(table: dict[str, Any]) -> dict[str, Any]:
        command = table.get(ident)
        if not isinstance(command, dict):
            raise CommandError("no such command", 404)
        if kind is not None or target is not None:
            new_kind = kind if kind is not None else command.get("kind")
            command["target"] = check(new_kind, target if target is not None else command.get("target"))
            command["kind"] = new_kind
        if clean is not None:
            command["phrase"] = clean
        return shown(command)

    return _update(folder, edit)


def remove(ident: Any, folder: Path | None = None) -> bool:
    if not isinstance(ident, str) or not _ID.match(ident):
        return False
    return bool(_update(folder, lambda table: table.pop(ident, None) is not None))


def get(ident: Any, folder: Path | None = None) -> dict[str, Any] | None:
    if not isinstance(ident, str) or not _ID.match(ident):
        return None
    found = _update(folder, lambda table: dict(table[ident]) if isinstance(table.get(ident), dict) else None)
    return found if found and found.get("kind") in KINDS else None


# ------------------------------------------------------------ running one

class _SameSchemes(urllib.request.HTTPRedirectHandler):
    """Follows a redirect only to another http or https address."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
        if urllib.parse.urlsplit(newurl).scheme not in ("http", "https"):
            return None
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(_SameSchemes())


def _first_line(raw: bytes, content_type: str) -> str:
    if raw and ("text" in content_type or "json" in content_type or "xml" in content_type or not content_type):
        text = raw.decode("utf-8", "replace")
        text = re.sub(r"<[^>]{0,200}>", " ", text)
        text = re.sub(r"\s+", " ", _CONTROL.sub(" ", text)).strip()
        return text[:80]
    return ""


def _http_get(target: dict[str, Any]) -> dict[str, Any]:
    url = _url(target.get("url"))
    request = urllib.request.Request(url, method="GET", headers={"User-Agent": "pluk-quick-command"})
    try:
        with _opener().open(request, timeout=RUN_TIMEOUT_S) as reply:
            status = int(getattr(reply, "status", 0) or reply.getcode() or 0)
            raw = reply.read(MAX_READ)
            content_type = str(reply.headers.get("Content-Type") or "").lower()
    except urllib.error.HTTPError as error:
        status = int(error.code)
        try:
            raw = error.read(MAX_READ) or b""
        except Exception:  # noqa: BLE001
            raw = b""
        content_type = str(error.headers.get("Content-Type") or "").lower() if error.headers else ""
    except (urllib.error.URLError, OSError, ValueError) as error:
        reason = getattr(error, "reason", error)
        if isinstance(reason, socket.timeout) or "timed out" in str(reason):
            return {"ok": False, "error": "timeout", "line": "Timeout"}
        return {"ok": False, "error": "unreachable", "line": "Unreachable"}
    words = _first_line(raw, content_type)
    line = f"HTTP {status}" + (f" · {words}" if words else "")
    return {"ok": 200 <= status < 400, "status": status, "line": line[:MAX_LINE]}


def magic_packet(mac: str) -> bytes:
    return b"\xff" * 6 + bytes.fromhex(mac.replace(":", "")) * 16


def _wake_on_lan(target: dict[str, Any]) -> dict[str, Any]:
    mac = _mac(target.get("mac"))
    address = _broadcast(target.get("broadcast")) or "255.255.255.255"
    port = _port(target.get("port"))
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sock.settimeout(RUN_TIMEOUT_S)
        sock.sendto(magic_packet(mac), (address, port))
    return {"ok": True, "line": f"Wake-on-LAN → {mac}"}


def _uptime_s() -> float | None:
    try:
        return float(Path("/proc/uptime").read_text(encoding="utf-8").split()[0])
    except (OSError, ValueError, IndexError):
        return None


def _span(seconds: float) -> str:
    minutes = int(seconds // 60)
    days, minutes = divmod(minutes, 1440)
    hours, minutes = divmod(minutes, 60)
    if days:
        return f"{days} d {hours} h"
    if hours:
        return f"{hours} h {minutes} min"
    return f"{minutes} min"


def gateway_running() -> bool | None:
    """Whether this home's Hermes gateway runs, from its own lock and PID files (no network); None when unknown."""
    try:
        from gateway.status import get_running_pid
    except Exception:  # noqa: BLE001 - not inside Hermes
        return None
    try:
        return get_running_pid(cleanup_stale=False) is not None
    except TypeError:
        try:
            return get_running_pid() is not None
        except Exception:  # noqa: BLE001
            return None
    except Exception:  # noqa: BLE001
        return None


def _disk_home() -> Path:
    try:
        from .store import hermes_root

        return hermes_root()
    except Exception:  # noqa: BLE001
        return Path.home()


def _server_status(_target: dict[str, Any]) -> dict[str, Any]:
    parts: list[str] = []
    info: dict[str, Any] = {}
    uptime = _uptime_s()
    if uptime is not None:
        info["uptime_s"] = int(uptime)
        parts.append("up " + _span(uptime))
    try:
        load = os.getloadavg()[0]
        info["load"] = round(load, 2)
        parts.append(f"load {load:.2f}")
    except (AttributeError, OSError):
        pass
    try:
        usage = shutil.disk_usage(_disk_home())
        used = round(100 * usage.used / usage.total) if usage.total else 0
        info["disk_used_pct"] = used
        parts.append(f"disk {used}%")
    except OSError:
        pass
    running = gateway_running()
    info["gateway"] = "unknown" if running is None else ("up" if running else "down")
    parts.append("gateway " + info["gateway"])
    return {"ok": running is not False, "line": " · ".join(parts)[:MAX_LINE], **info}


_RUNNERS = {"http_get": _http_get, "wake_on_lan": _wake_on_lan, "server_status": _server_status}


def execute(command: dict[str, Any]) -> dict[str, Any]:
    """Runs one kept command, at most RUN_TIMEOUT_S (and a little). Never raises."""
    kind = command.get("kind")
    runner = _RUNNERS.get(kind)
    if runner is None:
        return {"ok": False, "error": "unknown_kind", "line": "Unknown command"}
    started = time.monotonic()
    future = _pool.submit(runner, dict(command.get("target") or {}))
    try:
        result = future.result(timeout=RUN_TIMEOUT_S + 0.5)
    except concurrent.futures.TimeoutError:
        result = {"ok": False, "error": "timeout", "line": "Timeout"}
    except CommandError as error:
        result = {"ok": False, "error": "bad_target", "line": str(error)[:MAX_LINE]}
    except Exception:  # noqa: BLE001 - a socket refused, an odd host: one short line, no detail in the log
        result = {"ok": False, "error": "failed", "line": "Failed"}
    took = int((time.monotonic() - started) * 1000)
    # The id, the kind and the outcome only: never the address, its query or a MAC.
    logger.info("pluk_notify: quick command %s (%s) %s in %d ms", command.get("id"), kind,
                "ok" if result.get("ok") else result.get("error") or "not ok", took)
    return {"id": command.get("id"), "phrase": command.get("phrase"), "kind": kind, "ms": took, **result}


def run(ident: Any, folder: Path | None = None) -> dict[str, Any]:
    command = get(ident, folder)
    if command is None:
        raise CommandError("no such command", 404)
    return execute(command)
