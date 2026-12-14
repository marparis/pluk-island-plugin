"""`hermes pluk-notify`: what is set up, a test push, the paired devices. It never prints a key or a token."""

from __future__ import annotations

import argparse
import time
from pathlib import Path
from typing import Any

from . import delivery, events, sealing, store


def register_cli(parser: argparse.ArgumentParser) -> None:
    commands = parser.add_subparsers(dest="pluk_notify_action")
    commands.add_parser("status", help="Show what is set up, without revealing any secret")
    test = commands.add_parser("test", help="Send a test notification to every paired device")
    test.add_argument("--call", action="store_true", help="Ring like a call instead (the call's own path on the phone)")
    commands.add_parser("devices", help="List the paired devices")
    forget = commands.add_parser("forget", help="Remove a paired device")
    forget.add_argument("device", help="The device's id, or the start of it (see `devices`)")
    commands.add_parser("waiting", help="List what waits for the user right now")
    commands.add_parser("guard", help="Whether the injection guard is on, and how to turn it off")
    local = commands.add_parser("local-live", help="The key and flags that point your speech server at Local Live")
    local.add_argument("--address", default="",
                       help="The Dashboard's address as the speech server reaches it, such as http://127.0.0.1:PORT")
    local.add_argument("--new-key", action="store_true", help="Make a new key (the old one stops working)")
    _work_parser(commands)


def status() -> dict[str, Any]:
    """Shared with the Dashboard route: what the app's settings and the command both show."""
    current = store.Store()
    return {
        "version": _version(),
        "crypto": sealing.available(),
        "service_account": store.service_account() is not None,
        "firebase_config": store.firebase_config() is not None,
        "devices": len(current.devices()),
        "last_delivery": current.last_delivery(),
        "last_call": _last_call(current),
        "asked_calls": current.asked_calls(time.time()),
        "folder": str(store.data_dir()),
    }


def _version() -> str:
    import os

    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "plugin.yaml")
    try:
        with open(path, encoding="utf-8") as handle:
            for line in handle:
                key, _, value = line.partition(":")
                if key.strip() == "version":
                    return value.strip().strip("\"'")
    except OSError:
        pass
    return "0"


def _last_call(current: store.Store) -> dict[str, Any] | None:
    last = current.last_call()
    if not last:
        return None
    return {"at": last.get("at"), "fcm": last.get("fcm"), "answered": bool(last.get("answered"))}


def test_call_event() -> dict[str, Any]:
    """A test call: the call's own kind, so the phone rings it on its call channel (no agent, no conversation)."""
    return events.build(events.CALL, identifier=events.event_id("test-call", time.time()), title="PLUK Island",
                        body="Test call: if the phone rings, calls work.")


def test_event() -> dict[str, Any]:
    return events.build(events.TEST, identifier=events.event_id("test"), title="PLUK Island", body="Notifications work.")


def dispatch(args: argparse.Namespace) -> int:
    action = getattr(args, "pluk_notify_action", None)
    if action == "work":
        return _work(args)
    current = store.Store()
    if action == "test":
        result = delivery.deliver(test_call_event() if getattr(args, "call", False) else test_event())
        print(f"sent: {result['sent']}  removed (no longer registered): {result['gone']}  failed: {result['failed']}")
        if result["error"]:
            print(f"last error: {result['error']}")
        if not (result["sent"] or result["gone"] or result["failed"]):
            print("No device is paired yet: open PLUK Island on the phone, Settings > Notifications.")
        return 0 if result["failed"] == 0 else 1
    if action == "devices":
        devices = current.devices()
        if not devices:
            print("No device is paired.")
        for device_id, device in devices.items():
            when = time.strftime("%Y-%m-%d", time.localtime(float(device.get("paired_at") or 0)))
            kinds = ", ".join(device.get("kinds") or []) or "requests only"
            print(f"{device_id[:10]}  {device.get('name', '')}  paired {when}  also receives: {kinds}")
        return 0
    if action == "forget":
        matches = [key for key in current.devices() if key.startswith(args.device)]
        if len(matches) != 1:
            print("No single device starts with that id." if matches else "No device has that id.")
            return 1
        current.unpair(matches[0])
        print("Removed.")
        return 0
    if action == "guard":
        from . import guard

        on = guard.Guard().on()
        print("Injection guard: " + ("on" if on else "off"))
        print("Once a session has read outside content (the web, someone else's message) and private data, a call")
        print("that sends something out waits for the user's word. Turn it off in config.yaml with:")
        print("  pluk_notify:")
        print("    guard: false")
        return 0
    if action == "local-live":
        from . import local_live

        made = local_live.key(rotate=bool(getattr(args, "new_key", False)))
        print("Start Hugging Face speech-to-speech with these flags (keep the key private):")
        print(local_live.server_flags(args.address or "http://DASHBOARD-ADDRESS", made))
        if not args.address:
            print("(Replace http://DASHBOARD-ADDRESS with the Dashboard's address as the speech server reaches it, or pass --address.)")
        print("Then set voice.speech_server.url in the Hermes config to the speech server's address (ws://host:port).")
        return 0
    if action == "waiting":
        rows = current.waiting_list()
        if not rows:
            print("Nothing waits.")
        for row in rows:
            age = int(time.time() - float(row.get("created") or 0))
            print(f"{row.get('kind')}  {row.get('profile')}  {row.get('platform') or '?'}  {age}s  {row.get('description', '')[:80]}")
        return 0
    info = status()
    print(f"pluk_notify {info['version']}")
    print("updates: brought by the app; each service restarts itself when it is idle (see README)")
    print(f"folder: {info['folder']}")
    print(f"encryption library: {'ok' if info['crypto'] else 'MISSING (cryptography)'}")
    print(f"service-account.json: {'ok' if info['service_account'] else 'MISSING or not a service account key'}")
    print(f"google-services.json: {'ok' if info['firebase_config'] else 'MISSING, or it has no Android app com.pluk.island'}")
    print(f"paired devices: {info['devices']}")
    last = info["last_delivery"]
    if last:
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(float(last.get("at") or 0)))
        print(f"last delivery: {'ok' if last.get('ok') else 'FAILED: ' + str(last.get('error', ''))} ({when})")
    call = info["last_call"]
    if call:
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(float(call.get("at") or 0)))
        fcm_said = call.get("fcm")
        if not fcm_said:
            words = "built, no answer from Google recorded (it rang before this was recorded, or it is still on its way)"
        else:
            words = f"Google accepted it for {fcm_said.get('sent', 0)} device(s), failed {fcm_said.get('failed', 0)}" + (
                f" ({fcm_said.get('error')})" if fcm_said.get("error") else "")
        print(f"last call: {when}, {words}" + (", picked up" if call.get("answered") else ""))
    else:
        print("last call: none has rung yet (an accepted pluk_call_user rings only when its turn ends)")
    if info["asked_calls"]:
        print(f"calls waiting for their turn to end: {info['asked_calls']}")
    return 0


# ------------------------------------------------------------ `work`: a bot's workstreams, after Hermes Conduit's
# `conduit-push work` (its cli.py; MIT, (c) 2026 Hermes Conduit contributors). Off for every bot until turned on.

OWN_MODEL = "the bot's own"
_POLICY_LINES = {"lookups": "does quick things itself and hands longer work on",
                 "open": "does everything itself and starts work only when it's long"}


def _work_parser(commands: Any) -> None:
    work = commands.add_parser("work", help="Bot workstreams: this bot's Bot Chat coordinates work sessions of its own "
                                            "(on, off, status); off until turned on")
    work.add_argument("work_action", choices=["on", "off", "status"])
    work.add_argument("--policy", choices=["lookups", "open", "strict"], default=None,
                      help="for on: what the coordinator does itself: quick things, any tool for a few steps a "
                           "turn (lookups, the default), everything (open), or only coordinating (strict)")
    work.add_argument("--max-running", type=int, default=None, help="for on: workstreams running at once (default 4)")
    work.add_argument("--after-restart", choices=["continue", "ask"], default=None,
                      help="for on: a workstream a restart cut off with nothing uncertain in flight is continued "
                           "once (continue, the default) or left for the coordinator to ask about (ask)")
    work.add_argument("--approvals", choices=["chats", "ask", "off"], default=None,
                      help="for on: what the bot's workstreams ask approval for: as its chats do in Hermes (chats, "
                           "the default), the user's own go-ahead before a step that can't be undone (ask), or "
                           "nothing (off)")
    work.add_argument("--coordination", choices=["off", "ask", "auto"], default=None,
                      help="for on: how the Bot Chat keeps its workstreams working together in the turns it "
                           "starts itself: it asks you before it starts, stops or redirects work (ask, the "
                           "default), does those on its own (auto), or only passes reports on (off)")
    work.add_argument("--model", default=None, metavar="[PROVIDER:]MODEL",
                      help="for on: the model new workstreams start on, like anthropic:claude-sonnet-5-5; the "
                           "first colon ends the provider (\"bot\": the bot's own, the default)")


def _work_model_line(picked: dict) -> str:
    effort = picked.get("reasoning_effort")
    return (picked.get("model") or OWN_MODEL) + (f" at {effort} reasoning" if effort else "")


def _printable(text: Any) -> str:
    return "".join(ch if ch.isprintable() else " " for ch in str(text or ""))[:80]


def _work(args: argparse.Namespace) -> int:
    from hermes_constants import get_hermes_home

    from .pulse import work_store

    home = Path(get_hermes_home())
    action = args.work_action
    try:
        if action == "status" and not work_store.exists(home):
            print("Bot workstreams: off for this bot (PLUK keeps them off until you turn them on). "
                  "`hermes pluk-notify work on` turns them on; its chat titled \"Bot Chat\" then coordinates.")
            return 0
        return _work_on_registry(work_store.Store(home), args, action)
    except Exception as error:  # noqa: BLE001 - a registry that can't be read, said in a line
        print(f"Bot workstreams: couldn't read this bot's registry ({type(error).__name__}: {error}).")
        return 1


def _work_on_registry(store: Any, args: argparse.Namespace, action: str) -> int:
    from .pulse import work_store

    picked = (getattr(args, "model", None) or "").strip()
    provider, _, model = picked.partition(":") if ":" in picked else ("", "", picked)
    chosen = {"model": model.strip(), "provider": provider.strip()}
    if picked and picked.lower() != "bot" and not work_store.model_pick_ok(chosen):
        print("Bot workstreams: --model takes [provider:]model, like anthropic:claude-sonnet-5-5, "
              "or bot for the bot's own. Nothing changed.")
        return 2
    if action == "on":
        store.set_policy(args.policy or (store.policy() if store.policy() != "off" else work_store.DEFAULT_POLICY))
        if args.max_running is not None:
            store.set_max_running(args.max_running)
        if getattr(args, "after_restart", None):
            store.set_after_restart(args.after_restart)
        if getattr(args, "approvals", None):
            store.set_workstream_approvals(args.approvals)
            try:
                from .pulse import work_tool

                work_tool.end_bypasses(store.home)
            except Exception:  # noqa: BLE001 - each workstream's next send turns it back first
                pass
        if picked:
            store.set_workstream_model(None if picked.lower() == "bot" else chosen)
        if getattr(args, "coordination", None):
            store.set_coordination(args.coordination)
    elif action == "off":
        store.set_policy("off")
    mode = store.policy()
    print(f"Bot workstreams: {mode}"
          + (f" (the coordinator {_POLICY_LINES.get(mode, 'only coordinates')}; "
             f"up to {store.max_running()} running at once; after a restart, safe work is "
             f"{'continued' if store.after_restart() == 'continue' else 'left to ask about'}; workstream "
             f"approvals: {store.workstream_approvals()}; workstream model: "
             f"{_work_model_line(store.workstream_model())}; coordination: {store.coordination()})"
             if mode != "off" else ""))
    if action == "status" and mode != "off" and store.coordination() != "off":
        from .pulse import work_watch

        day = work_watch.metrics(store, time.time() - 24 * 3600.0)
        print(f"  coordination, last 24 h: the watch read {day['watch_reads']} time(s) ({day['watch_tokens']} tokens) "
              f"and flagged {day['flags']}; {day['hidden_turns']} work update turn(s); {day['sent']} message(s) sent "
              f"to workstreams")
    if action == "status":
        for work in store.list(include_closed=False, limit=20):
            print(f"  {work.ref}  {work.status:<11} {_printable(work.title)}")
    if action in ("on", "off"):
        print("Takes effect on the bot's next turn. Its chat titled \"Bot Chat\" is the coordinator.")
    return 0
