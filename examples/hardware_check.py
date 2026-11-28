# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
#
# Copyright (c) 2026 Square Beret

"""Stage 1 hardware check: pair, sign, ping and listen for events on a real device.

Usage:
    python examples/hardware_check.py <device-ip> [--port N]   pair, then test
    python examples/hardware_check.py <device-ip> --reuse      test with saved credentials (no pairing)
    python examples/hardware_check.py --list-mdns              list mDNS services on the LAN

Pairing asks for the six-digit code shown on the device (valid for 5 minutes).
Credentials are saved to your user config directory, never this folder.
Event listening runs until you press Enter, so there's no rush.
Paste the printed summary into Documentation/HARDWARE_CHECKS.md.
"""

from __future__ import annotations

import argparse
import asyncio
import sys

from open27.credentials import CredentialStore
from open27.transport import errors, pairing
from open27.transport.client import DEFAULT_PORT, DeviceClient
from open27.transport.events import EventStream


async def list_mdns(seconds: float) -> int:
    try:
        from zeroconf import ZeroconfServiceTypes
    except ImportError:
        print("Install the optional dependency first: pip install -e .[discovery]")
        return 1
    print(f"Browsing mDNS service types for {seconds:.0f} s...")
    types = await asyncio.to_thread(ZeroconfServiceTypes.find, timeout=seconds)
    for name in sorted(types):
        print(f"- {name}")
    print("Look for one that sounds like the device (e.g. codie / code27) and note it in HARDWARE_CHECKS.md.")
    return 0


async def listen_until_enter(stream: EventStream, findings: list[str]) -> None:
    async def consume() -> None:
        async for event in stream:
            print(f"  {event.source}:{event.topic} {str(event.data)[:200]}")
            findings.append(f"event: {event.source}:{event.topic}")

    consumer = asyncio.create_task(consume())
    enter = asyncio.create_task(asyncio.to_thread(input, "Listening for events. Talk to the device whenever you like; press Enter to finish.\n"))
    done, _ = await asyncio.wait({consumer, enter}, return_when=asyncio.FIRST_COMPLETED)
    await stream.close()
    consumer.cancel()
    if consumer in done and consumer.exception():
        raise consumer.exception()  # type: ignore[misc]


async def main(args: argparse.Namespace) -> int:
    findings: list[str] = []
    store = CredentialStore()
    async with DeviceClient(args.host, args.port) as client:
        try:
            await client.ping()
            findings.append(f"ping: ok on port {args.port}")
        except errors.Open27Error as exc:
            print(f"Ping failed: {exc!r}. Check the address and port, and that the device's HTTP API is enabled.")
            return 1

        if args.reuse:
            saved = [c for c in store.list() if c.host == args.host and c.port == args.port]
            if not saved:
                print("No saved credentials for this address; run once without --reuse to pair.")
                return 1
            client.credentials = saved[-1]
            findings.append(f"reused saved credentials for device_id={saved[-1].device_id}")
        else:
            info = await pairing.bootstrap(client)
            findings.append(f"bootstrap: logged_in={info.get('device_logged_in')} language={info.get('language')}")
            challenge = await pairing.request_pairing(client)
            code = await asyncio.to_thread(input, "Enter the six-digit code shown on the device: ")
            creds = await pairing.confirm_pairing(client, challenge, code)
            store.save(creds)
            findings.append(f"pairing: ok, device_id={creds.device_id}, version={creds.version}, scope={creds.auth_scope}")

        try:
            system = await client.get("/data/user/system")
            findings.append(f"signed GET /data/user/system: ok (HTTP {system.status_code})")
            if args.verbose:
                print(system.data)
        except errors.PairingRevoked as exc:
            findings.append(f"signed GET: pairing revoked (code={exc.code}), as expected after removing the app on the device")
            return report(findings, store)
        except errors.SignatureRejected as exc:
            findings.append(f"signed GET rejected: code={exc.code}. Payload-mode tokens may differ from the defaults.")
        except errors.Open27Error as exc:
            findings.append(f"signed GET failed: {exc!r}")

        if not args.no_events:
            stream = EventStream(client, ["chat_turn", "chat_history", "character_model"], max_reconnects=0)
            try:
                await listen_until_enter(stream, findings)
            except errors.Open27Error as exc:
                findings.append(f"events failed: {exc!r}. WebSocket signing parameter names may differ from the defaults.")

    return report(findings, store)


def report(findings: list[str], store: CredentialStore) -> int:
    print("\n=== Summary (paste into Documentation/HARDWARE_CHECKS.md) ===")
    for line in dict.fromkeys(findings):
        print(f"- {line}")
    print(f"Credentials file: {store.path}")
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("host", nargs="?", help="device IP address or host name")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"HTTP port (default {DEFAULT_PORT}, unconfirmed)")
    parser.add_argument("--reuse", action="store_true", help="use saved credentials instead of pairing")
    parser.add_argument("--no-events", action="store_true", help="skip the events test")
    parser.add_argument("--list-mdns", action="store_true", help="list mDNS service types on the LAN and exit")
    parser.add_argument("--verbose", action="store_true", help="print response data")
    args = parser.parse_args()
    if args.list_mdns:
        sys.exit(asyncio.run(list_mdns(5)))
    if not args.host:
        parser.error("host is required unless --list-mdns is used")
    sys.exit(asyncio.run(main(args)))
