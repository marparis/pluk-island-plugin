"""What a new chat's context holds before its first message (the system prompt, rules, skills, memory and tool
definitions) against the model's window, for the context ring the apps show from the start.

After Hermes Conduit's notifier (dashboard/api/context_baseline.py, MIT, (c) 2026 kaishi00 and the Hermes Conduit
contributors; see LICENSE-CONDUIT), adapted to this plugin.

Hermes counts this only for a session whose agent is built (``session.context_breakdown``); a new chat has none until
its first message, and making one ahead would store an empty chat. So it is measured the way Hermes' own
``hermes prompt-size`` does: an offline inspection agent for the profile, in a process of its own, that makes no model
call. Measured only when an app asks, kept 10 minutes per profile: nothing runs on its own.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, Tuple

MEASURE_TIMEOUT_S = 45.0
CACHE_TTL_S = 600.0
CHARS_PER_TOKEN = 4

# Hermes' category ids and its English labels (gateway.context.category.*), in its order.
LABELS = {
    "system_prompt": "System prompt",
    "tool_definitions": "Tool definitions",
    "rules": "Rules",
    "skills": "Skills",
    "memory": "Memory",
}

_cache: Dict[str, Tuple[float, Dict[str, Any]]] = {}
_cache_lock = threading.Lock()
_measure_locks: Dict[str, threading.Lock] = {}


class BaselineError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


def _tokens(chars: Any) -> int:
    return max(0, int(chars or 0) + CHARS_PER_TOKEN - 1) // CHARS_PER_TOKEN if isinstance(chars, (int, float)) else 0


def _chars(sizes: Any, key: str) -> int:
    value = sizes.get(key) if isinstance(sizes, dict) else None
    return int(value.get("chars") or 0) if isinstance(value, dict) else 0


def categories_from_prompt_size(data: Dict[str, Any]) -> list:
    """``hermes prompt-size --json`` as Hermes' breakdown categories: the rules (the context tier), skills index and
    memory taken out of the system prompt, as ``session.context_breakdown`` counts them."""
    total = _chars(data, "system_prompt")
    skills = _chars(data, "skills_index")
    memory = _chars(data, "memory") + _chars(data, "user_profile")
    rules = 0
    for section in data.get("sections") or []:
        if isinstance(section, (list, tuple)) and len(section) >= 2 and str(section[0]).startswith("context"):
            rules = int(section[1] or 0)
    tools = data.get("tools") if isinstance(data.get("tools"), dict) else {}
    tokens = {
        "system_prompt": _tokens(max(0, total - skills - memory - rules)),
        "tool_definitions": _tokens(tools.get("json_bytes") or 0),
        "rules": _tokens(rules),
        "skills": _tokens(skills),
        "memory": _tokens(memory),
    }
    return [{"id": key, "label": LABELS[key], "tokens": tokens[key]} for key in LABELS if tokens[key] > 0 or key == "system_prompt"]


def _measure(home: Path) -> Dict[str, Any]:
    env = {**os.environ, "HERMES_HOME": str(home)}
    try:
        done = subprocess.run(
            [sys.executable, "-m", "hermes_cli.main", "prompt-size", "--json"], env=env,
            stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace",
            timeout=MEASURE_TIMEOUT_S, start_new_session=True)
    except subprocess.TimeoutExpired:
        raise BaselineError(504, "Measuring the prompt took too long") from None
    except OSError as exc:
        raise BaselineError(500, f"Couldn't run Hermes to measure the prompt ({type(exc).__name__})") from None
    if done.returncode != 0:
        raise BaselineError(502, "Hermes couldn't measure the prompt")
    text = done.stdout or ""
    start = text.find("{")
    try:
        data = json.JSONDecoder().raw_decode(text[start:])[0] if start >= 0 else None
    except ValueError:
        data = None
    if not isinstance(data, dict):
        raise BaselineError(502, "Hermes' prompt measurement wasn't readable")
    return data


def _prompt(home: Path, measure=_measure) -> Dict[str, Any]:
    key = str(home)
    with _cache_lock:
        hit = _cache.get(key)
        if hit and hit[0] > time.monotonic():
            return hit[1]
        lock = _measure_locks.setdefault(key, threading.Lock())
    with lock:  # one measure per profile at a time: a second read waits and takes its answer
        with _cache_lock:
            hit = _cache.get(key)
            if hit and hit[0] > time.monotonic():
                return hit[1]
        data = measure(home)
        with _cache_lock:
            _cache[key] = (time.monotonic() + CACHE_TTL_S, data)
        return data


def _config(home: Path) -> Dict[str, Any]:
    try:
        import yaml  # Hermes depends on it

        with open(home / "config.yaml", encoding="utf-8") as f:
            data = yaml.safe_load(f)
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001 - no config yet: Hermes' defaults
        return {}


def window(home: Path, model: str, provider: str) -> Tuple[str, int]:
    """The model (the profile's own when none is named) and Hermes' window for it."""
    cfg = _config(home)
    section = cfg.get("model") if isinstance(cfg.get("model"), dict) else {}
    configured = str(section.get("default") or section.get("model") or "")
    name = model or configured
    own_provider = str(section.get("provider") or "")
    same = (not model or model == configured) and (not provider or provider == own_provider)
    provider = provider or (own_provider if same else "")
    length = section.get("context_length") if same else None
    if isinstance(length, int) and length > 0:
        return name, length
    try:
        from agent.model_metadata import get_model_context_length

        custom = cfg.get("custom_providers") if isinstance(cfg.get("custom_providers"), list) else None
        size = get_model_context_length(name, base_url=str(section.get("base_url") or "") if same else "",
                                        provider=provider, config_context_length=None, custom_providers=custom)
        return name, int(size or 0)
    except Exception:  # noqa: BLE001 - an older Hermes: the ring shows the count without a window
        return name, 0


def read(home: Path, model: str = "", provider: str = "", measure=_measure) -> Dict[str, Any]:
    categories = categories_from_prompt_size(_prompt(home, measure))
    name, size = window(home, model.strip()[:200], provider.strip()[:80])
    total = sum(c["tokens"] for c in categories)
    used = min(total, size) if size else total
    return {
        "categories": categories,
        "estimated_total": total,
        "context_used": used,
        "context_max": size,
        "context_percent": max(0, min(100, round(used / size * 100))) if size else 0,
        "context_estimated": True,
        "context_source": "baseline",
        "model": name,
    }
