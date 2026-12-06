# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
#
# Copyright (c) 2026 Square Beret

"""``open27`` command-line tool.

    open27 discover                 find devices on this network
    open27 pair HOST [--port N]     pair (asks for the code shown on the device)
    open27 devices                  list paired devices and whether they're online
    open27 status [DEVICE_ID]       connection and capability report
    open27 test [DEVICE_ID] [CHECK] run safe checks (tone, roundtrip, lights, animate)
    open27 mode [body|provider]     show or set the mode
    open27 provider status|set|restore   use your own AI model (and undo it)
    open27 unpair DEVICE_ID         forget a device's credentials
    open27 serve [--open] [--lan]   start the local service and setup page
    open27 restart [--port N]       restart the running service (picks up an update)
    open27 stop [--port N]          stop the running service
    open27 shortcut                 create a desktop shortcut (double-click to start)
    open27 autostart on|off|status  start the background service when you log in
    open27 token [--rotate]         show (or replace) the host token

Exit code 0 on success, 1 on failure, 2 on bad usage.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import os
import sys
from typing import Any

from . import __version__
from .credentials import CredentialStore, friendly_name
from .transport import discovery, errors, pairing
from .transport.client import DEFAULT_PORT, DeviceClient

_COLOUR = sys.stdout.isatty() and os.environ.get("NO_COLOR") is None


def _c(text: str, code: str) -> str:
    return f"\033[{code}m{text}\033[0m" if _COLOUR else text


def ok(text: str) -> None:
    print(_c("⬢ ", "32") + text)


def warn(text: str) -> None:
    print(_c("⬡ ", "33") + text)


def fail(text: str) -> int:
    print(_c("⬡ ", "31") + text, file=sys.stderr)
    return 1


def _pick(store: CredentialStore, device_id: str | None):
    paired = store.list()
    if device_id:
        paired = [c for c in paired if c.device_id.startswith(device_id)]
    if not paired:
        raise errors.Unauthorized("No paired device" + (f" matching {device_id}" if device_id else "") + ". Run: open27 pair HOST")
    if len(paired) > 1:
        raise errors.InvalidRequest("Several devices match; give a longer device ID")
    return paired[0]


async def cmd_discover(args: argparse.Namespace) -> int:
    print("Looking for devices on this network…")
    try:
        found = await discovery.discover(timeout=args.timeout)
    except errors.Unsupported as exc:
        return fail(exc.message)
    if not found:
        warn("No devices found. On Windows, allow Python through the firewall on private networks, "
             "or pair by address: open27 pair HOST")
        return 1
    for d in found:
        ok(f"{friendly_name(d.properties.get('name', d.name))}  {d.host}:{d.port}  firmware {d.properties.get('version', '?')}"
           f"  logged in: {d.logged_in}")
    return 0


async def cmd_pair(args: argparse.Namespace) -> int:
    store = CredentialStore()
    async with DeviceClient(args.host, args.port) as client:
        try:
            await client.ping()
        except errors.Open27Error:
            return fail(f"Nothing answered at {args.host}:{args.port}. Check the address and that the device's HTTP API is on.")
        challenge = await pairing.request_pairing(client)
        print("The device is showing a six-digit code (accept its Workshop terms first if asked).")
        code = args.code or input("Code: ")
        try:
            creds = await pairing.confirm_pairing(client, challenge, code, scope=args.scope)
        except errors.Open27Error as exc:
            with contextlib.suppress(errors.Open27Error):
                await pairing.cancel_pairing(client, challenge)
            return fail(f"Pairing failed: {exc.message}")
    store.save(creds)
    ok(f"Paired with CODIE ({creds.device_id[:12]}…), firmware {creds.version}")
    return 0


async def cmd_devices(args: argparse.Namespace) -> int:
    paired = CredentialStore().list()
    if not paired:
        warn("No paired devices. Run: open27 pair HOST")
        return 1
    for creds in paired:
        async with DeviceClient.from_credentials(creds, timeout=3, read_retries=0) as client:
            try:
                await client.ping()
                online = True
            except errors.Open27Error:
                online = False
        (ok if online else warn)(f"{creds.device_id[:12]}…  {friendly_name(creds.name)}  {creds.host}:{creds.port}  "
                                 f"{'online' if online else 'offline'}")
    return 0


async def cmd_status(args: argparse.Namespace) -> int:
    from .host.api import Device

    creds = _pick(CredentialStore(), args.device)
    async with Device(creds) as device:
        if not await device.online():
            return fail(f"{creds.host}:{creds.port} is not answering")
        report = await device.capabilities()
    ok(f"{friendly_name(creds.name)} online at {creds.host}:{creds.port}, firmware {report['firmware']}")
    marks = {"verified": _c("⬢ verified  ", "32"), "documented_untested": _c("⬡ untested  ", "33"),
             "unsupported": _c("⬡ unsupported", "90")}
    for cap in report["capabilities"]:
        print(f"   {marks[cap['status']]}  {cap['id']}")
    return 0


async def cmd_test(args: argparse.Namespace) -> int:
    from .diagnostics import CHECKS, run_check
    from .host.api import Device

    creds = _pick(CredentialStore(), args.device)
    names = [args.check] if args.check else ["tone"]
    if any(n not in CHECKS for n in names):
        return fail(f"Unknown check. Choose from: {', '.join(CHECKS)}")
    failures = 0
    async with Device(creds) as device:
        for name in names:
            print(f"Running {name}…")
            result = await run_check(device, name)
            if result.state == "completed":
                ok(f"{name}: completed")
            else:
                failures += 1
                fail(f"{name}: {result.state} {result.error.get('message') if result.error else ''}")
    return 1 if failures else 0


def cmd_mode(args: argparse.Namespace) -> int:
    from .settings import Settings

    settings = Settings()
    if not args.mode:
        print(settings.mode)
        return 0
    settings.mode = args.mode
    ok(f"Mode set to {args.mode}")
    if args.mode == "provider":
        print("   Connect your model with: open27 provider set --provider custom_openai_compatible --url http://ADDRESS:PORT/v1")
    return 0


def _print_provider_status(status: dict[str, Any]) -> None:
    names = {"llm": "language model", "vlm": "vision", "asr": "speech recognition", "tts": "voice",
             "memory": "memory (summaries, memories, diary)"}
    print(f"   backend {status['backend']}, conversation mode {status.get('architecture_name') or status['architecture']}"
          + ("  (Open27 changes in place; undo with: open27 provider restore)" if status["applied"] else ""))
    if status.get("editable") is False:
        warn("Open27 only changes jobs in the Speech Pipeline mode; this mode is shown as it is")
    for r in status["routes"]:
        where = (f"{r['provider']} {r['model'] or ''} at {r['base_url']}" if r["target"] == "provider"
                 else "CODE27's cloud" if r["target"] == "company_cloud"
                 else "same as the language model" if r["target"] == "conversation" else r["target"])
        if r.get("options"):
            where += "  (" + ", ".join(f"{k}={v}" for k, v in r["options"].items()) + ")"
        (ok if r["target"] in ("provider", "conversation") else warn)(f"{names.get(r['capability'], r['capability'])}: {where}")


async def cmd_provider(args: argparse.Namespace) -> int:
    from .host.api import Device

    creds = _pick(CredentialStore(), args.device)
    async with Device(creds) as device:
        setup = device.provider
        if args.action == "status":
            _print_provider_status(await setup.status())
            return 0
        if args.action == "restore":
            if not await setup.restore():
                warn("Nothing to restore: Open27 hasn't changed this device's AI settings.")
                return 0
            ok("Restored the device's previous AI settings.")
            _print_provider_status(await setup.status())
            return 0
        # set
        if not args.provider:
            choices = ", ".join(c["id"] for c in await setup.catalog())
            return fail(f"--provider is required ({choices})")
        key = None
        if args.key_env:
            key = os.environ.get(args.key_env)
            if not key:
                return fail(f"Environment variable {args.key_env} is empty")
        elif args.key:
            import getpass

            key = getpass.getpass("API key (sent to the device only, not stored by Open27): ") or None
        caps = [c.strip() for c in args.capabilities.split(",") if c.strip()]
        profile = await setup.save_profile(args.provider, base_url=args.url, api_key=key, capabilities=caps)
        print("Testing the connection from the device…")
        test = await setup.test_profile(profile["id"])
        if not test.ok:
            fail(f"The device couldn't use this provider: {test.error}")
            if test.hint:
                warn(test.hint)
            warn("Nothing was routed. Undo the saved profile with: open27 provider restore")
            return 1
        ok(f"Connected. Models: {', '.join(test.models) or '(none listed)'}")
        if not args.model:
            warn("Choose one and run again with --model NAME")
            return 1
        if test.models and args.model not in test.models:
            return fail(f"'{args.model}' isn't offered by this server. Choose from: {', '.join(test.models)}")
        status = await setup.apply(profile["id"], args.model, capabilities=caps, backend=args.backend)
        ok(f"CODIE now uses {args.model} for: {', '.join(caps)}")
        _print_provider_status(status)
        return 0


def cmd_unpair(args: argparse.Namespace) -> int:
    store = CredentialStore()
    creds = _pick(store, args.device)
    pairing.unpair(store, creds.device_id)
    ok(f"Forgot {creds.device_id[:12]}…. To revoke it on the device too, remove the app in its settings.")
    return 0


def cmd_token(args: argparse.Namespace) -> int:
    from .settings import Settings

    settings = Settings()
    print(settings.rotate_token() if args.rotate else settings.token)
    return 0


def cmd_serve(args: argparse.Namespace) -> int:
    try:
        from .host.server import serve
    except ImportError:
        return fail("The service needs the optional extra: pip install open27[serve]")
    import webbrowser

    url = f"http://127.0.0.1:{args.port}/"
    shown = url if not args.lan else f"http://<this computer's address>:{args.port}/"
    ok(f"Open27 is running. Setup page: {shown}  (Ctrl+C, the page's service menu or `open27 stop` to stop)")
    if args.lan:
        warn("LAN mode: other computers can reach the service; they need the host token (open27 token).")
    serve(port=args.port, lan=args.lan, on_ready=(lambda: webbrowser.open(url)) if args.open else None)
    return 0


def cmd_stop(args: argparse.Namespace) -> int:
    from .launcher import health, stop_service

    if health(args.port) is None:
        ok("Open27 isn't running.")
        return 0
    if not stop_service(args.port):
        return fail("Open27 didn't stop. Check that this is the same user account that started it.")
    ok("Open27 stopped.")
    return 0


def cmd_restart(args: argparse.Namespace) -> int:
    from .launcher import health, restart_service

    was_running = health(args.port) is not None
    if not restart_service(args.port, lan=args.lan):
        return fail("Open27 didn't come back. Start it with the shortcut or: open27 serve --open")
    info = health(args.port) or {}
    ok(f"Open27 {'restarted' if was_running else 'started'} (build {info.get('build', '?')}). "
       f"Setup page: http://127.0.0.1:{args.port}/")
    return 0


def cmd_autostart(args: argparse.Namespace) -> int:
    from .shortcut import autostart_enabled, set_autostart

    if args.action == "status":
        ok("Open27 starts when you log in." if autostart_enabled() else "Open27 doesn't start by itself.")
        return 0
    try:
        path = set_autostart(args.action == "on")
    except Exception as exc:
        return fail(f"Couldn't change it: {exc}")
    ok(f"Open27 will start when you log in ({path})." if args.action == "on" else "Open27 won't start by itself any more.")
    return 0


def cmd_shortcut(args: argparse.Namespace) -> int:
    from .shortcut import create_shortcut

    try:
        path = create_shortcut()
    except Exception as exc:  # platform tools can fail in many ways; report plainly
        return fail(f"Couldn't create the shortcut: {exc}")
    ok(f"Shortcut created: {path}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="open27", description="Bring your own brain to a CODE27 / CODIE device.")
    parser.add_argument("--version", action="version", version=f"open27 {__version__}")
    sub = parser.add_subparsers(dest="cmd")
    p = sub.add_parser("discover", help="find devices on this network")
    p.add_argument("--timeout", type=float, default=4.0)
    p = sub.add_parser("pair", help="pair with a device")
    p.add_argument("host")
    p.add_argument("--port", type=int, default=DEFAULT_PORT)
    p.add_argument("--code", help="the six-digit code (asked for if omitted)")
    p.add_argument("--scope", choices=["permanent", "session"], default="permanent")
    sub.add_parser("devices", help="list paired devices")
    p = sub.add_parser("status", help="connection and capability report")
    p.add_argument("device", nargs="?")
    p = sub.add_parser("test", help="run a safe check (default: tone)")
    p.add_argument("device", nargs="?")
    p.add_argument("--check", choices=["tone", "roundtrip", "lights", "animate", "screen", "expression"])
    p = sub.add_parser("mode", help="show or set the mode")
    p.add_argument("mode", nargs="?", choices=["body", "provider"])
    p = sub.add_parser("provider", help="use your own AI model (status, set, restore)")
    p.add_argument("action", choices=["status", "set", "restore"])
    p.add_argument("--device")
    p.add_argument("--provider", help="custom_openai_compatible for Ollama, LM Studio, llama.cpp…; or openai, xai, anthropic…")
    p.add_argument("--url", help="server address as CODIE sees it, e.g. http://192.168.1.20:11434/v1 (not localhost)")
    p.add_argument("--model")
    p.add_argument("--key", action="store_true", help="ask for an API key (hidden input)")
    p.add_argument("--key-env", metavar="VAR", help="read the API key from this environment variable")
    p.add_argument("--capabilities", default="llm", help="comma-separated: llm,vlm,asr,tts (default: llm)")
    p.add_argument("--backend", choices=["cloud", "local_harness"], help="also switch the device's backend (not needed for llm)")
    p = sub.add_parser("unpair", help="forget a device")
    p.add_argument("device")
    p = sub.add_parser("serve", help="start the local service and setup page")
    p.add_argument("--port", type=int, default=2727)
    p.add_argument("--lan", action="store_true", help="allow other computers (token required)")
    p.add_argument("--open", action="store_true", help="open the setup page in your browser")
    p = sub.add_parser("restart", help="restart the running service (same options)")
    p.add_argument("--port", type=int, default=2727)
    p.add_argument("--lan", action="store_true", help="if it isn't running: start it reachable from other computers")
    p = sub.add_parser("stop", help="stop the running service")
    p.add_argument("--port", type=int, default=2727)
    sub.add_parser("shortcut", help="create a desktop shortcut that starts Open27")
    p = sub.add_parser("autostart", help="start the background service when you log in")
    p.add_argument("action", choices=["on", "off", "status"])
    p = sub.add_parser("token", help="show the host token")
    p.add_argument("--rotate", action="store_true", help="replace it with a new one")
    return parser


_ASYNC = {"discover": cmd_discover, "pair": cmd_pair, "devices": cmd_devices, "status": cmd_status, "test": cmd_test,
          "provider": cmd_provider}
_SYNC = {"mode": cmd_mode, "unpair": cmd_unpair, "token": cmd_token, "serve": cmd_serve, "shortcut": cmd_shortcut,
         "stop": cmd_stop, "restart": cmd_restart, "autostart": cmd_autostart}


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.cmd:
        parser.print_help()
        return 0
    try:
        if args.cmd in _ASYNC:
            return asyncio.run(_ASYNC[args.cmd](args))
        return _SYNC[args.cmd](args)
    except errors.Open27Error as exc:
        return fail(exc.message)
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
