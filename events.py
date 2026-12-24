"""What a notification says: pure builders, no Hermes and no network here.

The text cleaning (`plain_text`, the MEDIA tag read as its file's name, the
[SILENT] sentinel, the clarify questions' shapes) is taken from
hermes-conduit-notifier's events.py (MIT, (c) 2026 Hermes Conduit
contributors) and reduced to what PLUK Island shows.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
import uuid
from typing import Any

# The kinds of events, as the app's settings name them.
APPROVAL = "approval.needed"
QUESTION = "input.needed"
REPLY = "response.ready"
FAILED = "turn.failed"
RESOLVED = "request.resolved"
# An agent is at work (which tool it uses now), and its turn is over: what the phone's "live" notification follows.
PROGRESS = "turn.progress"
ENDED = "turn.ended"
# Hermes rings the user (the agent used the pluk_call_user tool, and the user allowed calls).
CALL = "call.requested"
TEST = "test"
# One of the user's tasks came to its time (todos.py): sent by the server itself, no model asked.
TODO = "todo.due"
# The agent's own to-do list tool (Hermes' todo_list; "todo" before): its result is the whole list each time.
TODO_TOOLS = ("todo_list", "todo")
# The agent's few lines on the home screen (widget_note.py): drawn by the phone's widget, never a notification.
WIDGET = "widget.note"
# A conversation was read on one device: its reply notification goes off the others (the idea comes from Redde).
SEEN = "chat.seen"
# The end of the user's quiet hours: one notification sums up what came hushed (unasked.py)
RECAP = "quiet.recap"
# An agent asks the user a question to answer later (question_forms.py), and that form was answered or taken back.
FORM = "form.asked"
FORM_CLOSED = "form.closed"
# The agent waits for something only the user may type: a sudo password, a secret, a password manager's unlock, a
# one-time code, or whether to save a login. The phone only says so and opens the chat: nothing secret goes through a
# notification, and no answer comes from one (the idea comes from Nous' Hermes Mobile; this code is ours).
SECRET = "secret.needed"
# What is asked, by the words the app knows: the app writes its own sentence for each.
SECRET_NEEDS = ("sudo", "secret", "unlock", "code", "login")
# The agent asked the phone for something (phone_access.py): a silent nudge with no words, the phone looks for its
# requests and answers them; nothing is shown (the idea comes from Nous' Hermes Mobile; this code is ours).
PHONE_ASK = "phone.ask"
# A message of the user's Matrix server should ring the phone (matrix_push.py): its ids only, never its text.
MATRIX = "matrix.message"
# A draft of the agent that reads the allowed conversations (matrix_agent.py): its room, its id, never its text
MATRIX_DRAFT = "matrix.draft"
MAX_NOTE_LINES = 4

# What a device may ask not to receive. Requests always go.
OPTIONAL_KINDS = ("reply", "reply_telegram", "failure", "progress")
# These never wake a sleeping phone: they are shown when it is awake anyway, and are worth nothing a moment later.
QUIET_KINDS = (RESOLVED, PROGRESS, ENDED, WIDGET, SEEN, FORM_CLOSED)

MAX_QUESTIONS = 8
MAX_CHOICES = 8
# An FCM data message holds 4096 bytes in all. The sealed body is base64 of
# the JSON plus a 16-byte tag, beside the envelope's own fields.
MAX_EVENT_BYTES = 2600
REPLY_BODY_CHARS = 1000

_PROFILE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}\Z")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


def event_id(prefix: str, *parts: Any) -> str:
    values = [str(part).strip() for part in parts if str(part or "").strip()]
    if values:
        digest = hashlib.sha256(json.dumps(values, separators=(",", ":")).encode()).hexdigest()[:24]
        return f"{prefix}:{digest}"
    return f"{prefix}:{uuid.uuid4().hex[:24]}"


def routing_id(value: Any, maximum: int = 512) -> str:
    """A session id or key kept whole, or "" (a cut id names another chat, or none)."""
    if not isinstance(value, str) or not value or _CONTROL.search(value):
        return ""
    return value if len(value.encode("utf-8", "replace")) <= maximum else ""


def profile_name(value: Any) -> str:
    return value if isinstance(value, str) and _PROFILE.match(value) else "default"


_CHAT = re.compile(r"^-?[0-9]{1,20}$")
_THREAD = re.compile(r"^[0-9]{1,10}$")


def build(
    kind: str,
    *,
    identifier: str,
    profile: str = "default",
    session_id: str = "",
    session_key: str = "",
    platform: str = "",
    title: str = "",
    body: str = "",
    command: str = "",
    request_id: str = "",
    questions: list[dict[str, Any]] | None = None,
    tool: str = "",
    chat: str = "",
    thread: str = "",
    place: str = "",
    root: str = "",
    expires: int | None = None,
    lines: list[str] | None = None,
    until: int | None = None,
    step: tuple[int, int, str] | None = None,
    unasked: bool = False,
    urgent: bool = False,
    need: str = "",
    since: int | None = None,
    asks: str = "",
    now: float | None = None,
) -> dict[str, Any]:
    event: dict[str, Any] = {"id": identifier, "type": kind, "ts": int(now if now is not None else time.time()),
                             "profile": profile_name(profile)}
    if routing_id(session_id):
        event["session_id"] = session_id
    if routing_id(session_key):
        event["session_key"] = session_key
    if platform:
        event["platform"] = clean(platform, 32)
    # Where in Telegram it was said (the chat's number, and the topic's in a forum), so a tap opens that conversation.
    # Numbers only: no name, no word of the conversation.
    if platform == "telegram" and isinstance(chat, str) and _CHAT.match(chat):
        event["chat"] = chat
        if isinstance(thread, str) and _THREAD.match(thread):
            event["thread"] = thread
    if title:
        event["title"] = shown_clean(title, 120)
    # Where the chat lives (its scheduled job or project), and the chat it continues after a compression (push_place.py)
    if place and kind in (REPLY, FAILED):
        event["place"] = shown_clean(place, 60)
    if root and root != session_id and routing_id(root) and kind in (REPLY, FAILED, PROGRESS, ENDED):
        event["root"] = root
    if body:
        # A reply shows up to 1000 characters with its Reply button (Conduit's); anything else stays short
        event["body"] = shown_clean(body, REPLY_BODY_CHARS if kind == REPLY else 500)
    if command and kind == APPROVAL:
        # Whole or not at all on the lock screen's side: the app shows a cut command as cut and only lets it be denied.
        event["command"] = command[:600]
        if len(command) > 600:
            event["command_cut"] = True
    if request_id:
        event["request_id"] = clean(request_id, 80)
    if questions and kind == QUESTION:
        event["questions"] = questions[:MAX_QUESTIONS]
    if tool and kind == PROGRESS:
        event["tool"] = clean(tool, 64)
    # when the turn began (unix seconds): the phone's live line counts the time since (after Nous' Hermes Mobile)
    if isinstance(since, int) and since > 0 and kind == PROGRESS:
        event["since"] = since
    # the agent waits on the user (an approval, a question, a secret): its live line says so, with what it asks
    if asks in ("approval", "question", "secret") and kind == PROGRESS:
        event["asks"] = asks
    # how far the agent's to-do list is ("3 of 6") and the item under way: the phone's live line (after Redde)
    if step and kind == PROGRESS:
        done, total, doing = step
        if isinstance(done, int) and isinstance(total, int) and 0 <= done <= total and 0 < total <= 100:
            event["done"], event["total"] = done, total
            if doing:
                event["doing"] = shown_clean(doing, 80)
    # When Hermes stops waiting for this request (unix seconds): the phone takes it off by itself then
    if isinstance(expires, int) and expires > 0 and kind in (APPROVAL, QUESTION, FORM):
        event["expires"] = expires
    # a reply the user did not ask for (Pulse's, a scheduled job's): quiet hours and the daily limit apply (unasked.py)
    if unasked and kind == REPLY:
        event["unasked"] = True
        if urgent:
            event["urgent"] = True
    if kind == SECRET and need in SECRET_NEEDS:
        event["need"] = need
    if kind == WIDGET:
        if lines:
            event["lines"] = [clean(x, 80) for x in lines if isinstance(x, str) and x.strip()][:MAX_NOTE_LINES]
        if isinstance(until, int) and until > 0:
            event["until"] = until
    return fit(event)


def plan_progress(result: Any) -> tuple[int, int, str] | None:
    """(done, total, the item under way) from a todo_list result ({"todos": [{content, status}]}); cancelled items
    do not count. None when it is not such a list."""
    try:
        data = json.loads(result) if isinstance(result, str) else result
    except ValueError:
        return None
    todos = data.get("todos") if isinstance(data, dict) else None
    if not isinstance(todos, list) or not todos:
        return None
    kept = [t for t in todos[:100] if isinstance(t, dict) and t.get("status") != "cancelled"]
    if not kept:
        return None
    done = sum(1 for t in kept if t.get("status") == "completed")
    doing = next((t.get("content") for t in kept if t.get("status") == "in_progress" and isinstance(t.get("content"), str)), "")
    return done, len(kept), doing


def fit(event: dict[str, Any], maximum: int = MAX_EVENT_BYTES) -> dict[str, Any]:
    """[event] cut down until it fits one FCM message: choices first, then the command, then the body."""
    def size() -> int:
        return len(json.dumps(event, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))

    if size() <= maximum:
        return event
    event = dict(event)
    if "questions" in event:
        event["questions"] = [{k: v for k, v in q.items() if k != "choices"} for q in event["questions"]][:2]
        event["questions_cut"] = True
    if size() > maximum and "command" in event:
        event["command"] = event["command"][:200]
        event["command_cut"] = True
    while size() > maximum and len(event.get("body", "")) > 40:
        event["body"] = event["body"][: len(event["body"]) // 2]
    if size() > maximum:
        for key in ("questions", "command", "body", "title"):
            event.pop(key, None)
    return event


def wants(kinds: Any, event: dict[str, Any]) -> bool:
    """Whether a device whose settings are [kinds] receives [event]. Requests, their end and tests always go."""
    kind = event.get("type")
    if kind in (APPROVAL, QUESTION, RESOLVED, TEST, CALL, TODO, WIDGET, SEEN, RECAP, FORM, FORM_CLOSED, PHONE_ASK, MATRIX, MATRIX_DRAFT):
        return True  # a reminder is one the user set: that was the choice  # a call only exists when the user turned calls on: that was the choice
    chosen = set(kinds) if isinstance(kinds, (list, tuple, set)) else set(OPTIONAL_KINDS)
    if kind == REPLY:
        if event.get("platform") == "telegram":
            return "reply_telegram" in chosen
        return "reply" in chosen
    if kind == FAILED:
        return "failure" in chosen
    if kind in (PROGRESS, ENDED):
        return "progress" in chosen
    return False


# ---------------------------------------------------------------- clarify questions


def flatten_choice_labels(choices: Any) -> list[str]:
    if not isinstance(choices, list):
        return []
    labels: list[str] = []
    for choice in choices:
        label = ""
        if isinstance(choice, str):
            label = choice.strip()
        elif isinstance(choice, dict):
            for key in ("label", "description", "text", "title"):
                value = choice.get(key)
                if isinstance(value, str) and value.strip():
                    label = value.strip()
                    break
        if label:
            labels.append(shown_clean(label, 80))
    return labels[:MAX_CHOICES]


def normalize_questions(args: Any) -> list[dict[str, Any]]:
    """Every shape the clarify tool is called with, as one list. Question ids are minted the way Hermes' own
    normalizer mints them (`q<index>` from the raw position), so they name the same questions as the gateway's."""
    if not isinstance(args, dict):
        return []
    raw = args.get("questions")
    if isinstance(raw, list) and raw:
        out: list[dict[str, Any]] = []
        for index, item in enumerate(raw[:MAX_QUESTIONS]):
            if isinstance(item, str):
                item = {"question": item}
            if not isinstance(item, dict):
                return []
            text = str(item.get("question") or "").strip()
            if not text:
                return []
            entry: dict[str, Any] = {"qid": f"q{index}", "question": shown_clean(text, 300)}
            labels = flatten_choice_labels(item.get("choices"))
            if labels:
                entry["choices"] = labels
            out.append(entry)
        return out
    for key in ("question", "prompt", "message"):
        value = args.get(key)
        if isinstance(value, str) and value.strip():
            entry = {"qid": "q0", "question": shown_clean(value, 300)}
            labels = flatten_choice_labels(args.get("choices"))
            if labels:
                entry["choices"] = labels
            return [entry]
    return []


# ---------------------------------------------------------------- text


def is_silent_response(value: Any) -> bool:
    """True for Hermes' no-notification sentinel, as its cron lane reads it (gateway.response_filters): "[SILENT]" (or a
    bare SILENT / NO_REPLY / NO REPLY) as the whole reply or alone on its first or last line, or "[SILENT]" opening it
    ("[SILENT] No changes"). Also a reply that ends with "[SILENT]" ("Nothing new today. [SILENT]", the user's crons,
    24 December). Nobody is notified of such a reply. A mention in the middle of a sentence is not one."""
    if not isinstance(value, str) or not value.strip():
        return False
    text = value.strip().casefold()
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if text.startswith("[silent]") or text.rstrip(" .!*_`").endswith("[silent]"):
        return True
    return any(line.strip(" .!*_`") in _SILENCE_WORDS for line in (lines[0], lines[-1]))


_SILENCE_WORDS = frozenset({"[silent]", "silent", "no_reply", "no reply", "[no_reply]"})


_FENCE = re.compile(r"^\s{0,3}(```|~~~)")
_HEADING = re.compile(r"^\s{0,3}#{1,6}\s+")
_QUOTE = re.compile(r"^\s{0,3}>\s?")
_BULLET = re.compile(r"^(\s*)[-*+]\s+(?:\[[ xX]\]\s+)?")
_RULE = re.compile(r"^\s{0,3}([-*_])(\s*\1){2,}\s*\Z")
_TABLE_RULE = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?\s*\Z")
_IMAGE = re.compile(r"!\[([^\]]*)\]\([^)]*\)")
_LINK = re.compile(r"\[([^\]]+)\]\([^)]*\)")
_STRONG = re.compile(r"(\*\*|__)(?=\S)(.+?)(?<=\S)\1")
_EMPHASIS = re.compile(r"(?<![\w*])\*(?=\S)([^*]+?)(?<=\S)\*(?![\w*])")
_UNDERSCORE_EMPHASIS = re.compile(r"(?<![\w_])_(?=\S)([^_]+?)(?<=\S)_(?![\w_])")
_STRIKE = re.compile(r"~~(?=\S)(.+?)(?<=\S)~~")
# A file Hermes attached: `MEDIA:/path/to/file.png`, quoted or not. A push shows its name, never the host's path.
_MEDIA_TAG = re.compile(r"""[`"']?MEDIA:[^\S\n]*(?P<path>`[^`\n]+`|"[^"\n]+"|'[^'\n]+'|(?:~/|/|[A-Za-z]:[/\\])[^\s`"'<>]+)[`"']?""")
_MEDIA_DIRECTIVE = re.compile(r"\[\[(?:audio_as_voice|as_document)\]\]")
_CACHE_NAME = re.compile(r"^(?:img|audio|video|doc)_[0-9a-f]{12}(?:_(?P<name>.+))?$", re.IGNORECASE)
_HASH_NAME = re.compile(r"^[0-9a-f-]{16,}$", re.IGNORECASE)


def _attachment(match: re.Match) -> str:
    path = match.group("path").strip().strip("`\"'").rstrip(".,;:!?)]}*_~")
    name = re.split(r"[/\\]", path.rstrip("/\\"))[-1]
    stem, dot, ext = name.rpartition(".")
    if not dot:
        stem, ext = name, ""
    cached = _CACHE_NAME.match(name) or _CACHE_NAME.match(stem)
    if cached:
        name = cached.group("name") or ""
    if not name or (not cached and _HASH_NAME.match(stem)):
        name = ext.upper()
    return f"\U0001F4CE {name}".rstrip()


def media_free(value: str) -> str:
    return _MEDIA_TAG.sub(_attachment, _MEDIA_DIRECTIVE.sub("", value))


def plain_text(value: Any) -> str:
    """A Markdown reply as a notification shows it: the words without the markup, and an attached file as its
    name. Code inside a fence stays: it is the content."""
    if not isinstance(value, str):
        return ""
    lines: list[str] = []
    fenced = False
    for line in value.splitlines():
        if _FENCE.match(line):
            fenced = not fenced
            continue
        if fenced:
            lines.append(line)
            continue
        line = media_free(_QUOTE.sub("", line))
        if _RULE.match(line) or _TABLE_RULE.match(line):
            continue
        line = _HEADING.sub("", line)
        line = _BULLET.sub(r"\1• ", line)
        if line.lstrip().startswith("|"):
            line = " · ".join(cell.strip() for cell in line.strip().strip("|").split("|") if cell.strip())
        line = _LINK.sub(r"\1", _IMAGE.sub(r"\1", line))
        line = _STRONG.sub(r"\2", line)
        line = _STRIKE.sub(r"\1", _UNDERSCORE_EMPHASIS.sub(r"\1", _EMPHASIS.sub(r"\1", line)))
        lines.append(line.replace("`", ""))
    return "\n".join(lines).strip()


def shown_clean(value: Any, maximum: int) -> str:
    """One line, bounded, with any MEDIA tag read as its attachment."""
    return clean(media_free(value) if isinstance(value, str) else value, maximum)


def clean(value: Any, maximum: int) -> str:
    if not isinstance(value, str):
        return ""
    return " ".join(value.split())[:maximum]
