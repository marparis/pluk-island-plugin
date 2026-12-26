# Taken from Hermes Conduit's notifier plugin (hermes-conduit-notifier v0.238.1, reply_sources.py).
# MIT License, Copyright (c) 2026 Hermes Conduit contributors: see LICENSE-CONDUIT in this folder.
# Changed for PLUK Island: a PLUK stand-in, with only is_messaging and the names it reads, which Pulse's Do it uses (pulse_followup).
"""PLUK stand-in for Hermes Conduit's reply_sources: whether a chat lives on one of Hermes' messaging platforms."""

from __future__ import annotations

_MESSAGING_FALLBACK = frozenset({
    "telegram", "discord", "whatsapp", "whatsapp_cloud", "slack", "signal", "mattermost", "matrix", "email",
    "sms", "dingtalk", "api_server", "webhook", "msgraph_webhook", "feishu", "wecom", "wecom_callback",
    "weixin", "bluebubbles", "qqbot", "yuanbao", "relay", "homeassistant", "teams",
})
_NOT_MESSAGING = frozenset({"", "local", "cli", "tui", "desktop", "gui", "cron"})


def is_messaging(name: str) -> bool:
    """Whether ``name`` is one of Hermes' messaging platforms (Pulse's Do it
    reads it for a card's chat, issue 3827)."""
    return _is_messaging(name)


def _is_messaging(name: str) -> bool:
    if name in _NOT_MESSAGING:
        return False
    try:
        from gateway.config import Platform
    except Exception:  # noqa: BLE001 — an older or trimmed Hermes
        return name in _MESSAGING_FALLBACK
    try:
        # Plugin platforms (Buzz, IRC…) resolve too; anything else raises,
        # and a name this Hermes doesn't know is unknown here too.
        return Platform(name) is not None
    except Exception:  # noqa: BLE001
        return False
