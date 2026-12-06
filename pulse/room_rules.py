# After Hermes Conduit's notifier plugin (hermes-conduit-notifier v0.238.1, room_rules.py).
# MIT License, Copyright (c) 2026 Hermes Conduit contributors: see LICENSE-CONDUIT in this folder.
# Changed for PLUK Island: a PLUK stand-in, with only the room work tool's name and the credential scrub.
"""Conduit's rules for rooms with other people's agents. PLUK has no rooms: the room work tool's name, and the
scrub of credential-shaped text before a line leaves (Conduit's patterns, unchanged)."""
import re

WORK_TOOL = "pluk_room_work"
REDACTED = "[credential removed]"
_CREDENTIALS = (
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|\Z)"),
    re.compile(r"\bsk-(?:[A-Za-z0-9]+-){0,3}[A-Za-z0-9_-]{16,}"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}|\bgithub_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"\bxox[abposr]-[A-Za-z0-9-]{10,}"),
    re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{35}"),
    re.compile(r"\bxai-[A-Za-z0-9]{32,}"),
)
_BEARER = re.compile(r"\b(Bearer\s+)[A-Za-z0-9._~+/-]{16,}=*", re.IGNORECASE)


def scrub(text: str) -> str:
    """``text`` with credential-shaped strings replaced."""
    for pattern in _CREDENTIALS:
        text = pattern.sub(REDACTED, text)
    return _BEARER.sub(lambda match: match.group(1) + REDACTED, text)
