"""Pulse, taken from Hermes Conduit's notifier plugin (hermes-conduit-notifier v0.238.1; MIT License, Copyright (c)
2026 Hermes Conduit contributors, see LICENSE-CONDUIT in this folder).

Pulse is an assistant that speaks first: once a chat goes quiet it keeps what matters (what Hermes promised, what the
user said they would do, what they asked to be told about), checks on each, and brings it up at the right time as a
card, with a notification when it is worth one; the user's reactions teach it what to bring up. Off unless turned on.

Each module here is Conduit's, unchanged but for the lines its first comment lists. What needs an iPhone (the phone's
calendar and reminders, where the user is, shops on the way, the Shortcuts inbox) finds no phone store in this plugin
and stays off, as Conduit itself allows ("no phone store in this build"). pluk_notify wires Pulse into its hooks
(../pulse_hooks.py) and its Dashboard routes (../pulse_api.py, mounted by ../dashboard/plugin_api.py).

Since v0.238.1, memory_fence.py (Conduit's room_memory and review_notices, Pulse's part) keeps Pulse's own turns out
of Hermes' memory: the memory provider, and the background review that writes MEMORY.md and USER.md. pulse_asks.py is
"@pulse, remind me Friday": the pluk_pulse_add tool in any chat, and POST /pulse/asks for the app's +. reply_sources.py
and room_identity.py are stand-ins with only what Pulse reads of Conduit's.

Since v0.6.2 this folder also holds Conduit's bot workstreams (work_store, work_broker, work_coord, work_models,
work_trees, work_watch, work_tool, directory_store, directory_tool, turn_surface, session_titles, forks, degraded,
hermes_store, screen_lock): a bot's Bot Chat hands work to hidden sessions W1, W2... and the apps' Work panel shows
them. Off for every bot until `hermes -p <bot> pluk-notify work on`; ../work_hooks.py and ../work_api.py wire them in.
Rooms are not in PLUK: calls, clarify_loop, client, room_* and present_store are stand-ins that say so.
"""
