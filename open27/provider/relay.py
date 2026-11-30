# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
#
# Copyright (c) 2026 Square Beret

"""Relay: let CODIE reach a model server that only listens on this computer.

Ollama, LM Studio and similar servers listen on ``127.0.0.1`` by default.
Making them listen on every address opens them, without a password, to the
whole network, and changing their settings can break other software on the
same computer. Instead, Open27 listens on this computer's network address on
a port of its own and passes each connection straight through to the local
server, byte for byte (streamed replies are not buffered).

Only addresses on the allow list get through: the paired CODIE and this
computer itself. Everyone else is disconnected immediately. That's a filter
by address, not authentication; it is only as strong as the local network.

Relays live in Open27's background service, not in the setup page, so they
keep working with the page closed, and stop when the service stops.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit, urlunsplit

log = logging.getLogger("open27.relay")
PORT_TRIES = 20
_BUFFER = 64 * 1024


def split_target(base_url: str, this_computer: set[str] | None = None) -> tuple[str, int, str]:
    """``(host, port, path)`` of the server to relay to. This computer's own addresses become ``127.0.0.1``."""
    parts = urlsplit(base_url if "//" in base_url else "http://" + base_url)
    host = (parts.hostname or "127.0.0.1").lower()
    port = parts.port or (443 if parts.scheme == "https" else 80)
    if host in {"localhost", "::1", "0.0.0.0"} | set(this_computer or ()):
        host = "127.0.0.1"
    return host, port, parts.path.rstrip("/")


def relayed_url(base_url: str, listen_host: str, listen_port: int) -> str:
    """The address CODIE uses: the original URL with host and port replaced by the relay's."""
    parts = urlsplit(base_url if "//" in base_url else "http://" + base_url)
    return urlunsplit((parts.scheme or "http", f"{listen_host}:{listen_port}", parts.path.rstrip("/"), "", ""))


@dataclass
class Relay:
    key: str
    listen_host: str
    listen_port: int
    target_host: str
    target_port: int
    allow: set[str]
    server: asyncio.AbstractServer | None = None
    connections: int = 0
    refused: int = 0
    bytes_to_server: int = 0
    bytes_from_server: int = 0
    last_used_ms: int = 0
    tasks: set[asyncio.Task[Any]] = field(default_factory=set)

    def info(self) -> dict[str, Any]:
        return {"listen": f"{self.listen_host}:{self.listen_port}", "target": f"{self.target_host}:{self.target_port}",
                "allow": sorted(self.allow), "connections": self.connections, "refused": self.refused,
                "bytes_to_server": self.bytes_to_server, "bytes_from_server": self.bytes_from_server,
                "last_used_ms": self.last_used_ms}


class RelayManager:
    """Relays by key (Open27 uses the saved service's id)."""

    def __init__(self) -> None:
        self.relays: dict[str, Relay] = {}

    def get(self, key: str) -> Relay | None:
        return self.relays.get(key)

    async def ensure(self, key: str, *, listen_host: str, target_host: str, target_port: int, allow: set[str],
                     port: int | None = None) -> Relay:
        """Start (or keep, or move) a relay. Tries ``port`` first, then the next ports up.

        An existing relay with the same address and target is kept and only its allow list updated, so
        connections in progress aren't cut.
        """
        current = self.relays.get(key)
        if current and current.listen_host == listen_host and (current.target_host, current.target_port) == (target_host, target_port) \
                and (port is None or current.listen_port == port):
            current.allow = set(allow)
            return current
        if current:
            await self.close(key)
        first = port or target_port + 1
        last_error: OSError | None = None
        for candidate in range(first, first + PORT_TRIES):
            relay = Relay(key, listen_host, candidate, target_host, target_port, set(allow))
            try:
                relay.server = await asyncio.start_server(lambda r, w, rel=relay: self._handle(rel, r, w), listen_host, candidate)
            except OSError as exc:  # port taken (or the address isn't on this computer any more)
                last_error = exc
                continue
            self.relays[key] = relay
            log.info("relay %s listening on %s:%s -> %s:%s", key, listen_host, candidate, target_host, target_port)
            return relay
        raise OSError(f"No free port for the relay near {first}: {last_error}")

    async def close(self, key: str) -> bool:
        relay = self.relays.pop(key, None)
        if relay is None:
            return False
        if relay.server is not None:
            relay.server.close()
        # Cut open connections first: CODIE keeps its connection alive, and wait_closed() waits for every
        # connection to end, so waiting first would hang shutdown and restart forever.
        for task in list(relay.tasks):
            task.cancel()
        if relay.server is not None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(relay.server.wait_closed(), 3)
        return True

    async def close_all(self) -> None:
        for key in list(self.relays):
            await self.close(key)

    def keys(self) -> set[str]:
        return set(self.relays)

    async def _handle(self, relay: Relay, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        peer = (writer.get_extra_info("peername") or ("?",))[0]
        if peer.startswith("::ffff:"):
            peer = peer[7:]
        if peer not in relay.allow:
            relay.refused += 1
            log.warning("relay %s refused a connection from %s", relay.key, peer)
            writer.close()
            return
        try:
            up_reader, up_writer = await asyncio.wait_for(asyncio.open_connection(relay.target_host, relay.target_port), 5)
        except (OSError, asyncio.TimeoutError):
            log.warning("relay %s couldn't reach %s:%s", relay.key, relay.target_host, relay.target_port)
            writer.close()
            return
        relay.connections += 1
        task = asyncio.current_task()
        if task:
            relay.tasks.add(task)
        try:
            await asyncio.gather(_pipe(reader, up_writer, relay, "bytes_to_server"),
                                 _pipe(up_reader, writer, relay, "bytes_from_server"))
        finally:
            if task:
                relay.tasks.discard(task)
            for w in (writer, up_writer):
                with contextlib.suppress(Exception):
                    w.close()


async def _pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, relay: Relay | None = None,
                counter: str = "") -> None:
    import time

    try:
        while True:
            chunk = await reader.read(_BUFFER)
            if not chunk:
                break
            if relay is not None:
                setattr(relay, counter, getattr(relay, counter) + len(chunk))
                relay.last_used_ms = int(time.time() * 1000)
            writer.write(chunk)
            await writer.drain()
    except (ConnectionError, OSError, asyncio.CancelledError):
        pass
    finally:
        with contextlib.suppress(Exception):
            if writer.can_write_eof():
                writer.write_eof()


async def answers_http(url: str, timeout: float) -> bool:
    """True if anything answers HTTP at ``url`` (any status counts: the server is there)."""
    import httpx

    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            await client.get(url)
        return True
    except httpx.HTTPError:
        return False


async def check_reachable(base_url: str, this_computer: str | None, timeout: float = 3.0) -> dict[str, Any]:
    """Check a server from this computer: at ``127.0.0.1`` (``local``) and at this computer's network address
    (``network``, what CODIE would use). ``suggest_relay`` is true when only the first works: the server
    listens on this computer only. Servers on other machines are checked at their own address."""
    here = {this_computer} if this_computer else set()
    host, port, path = split_target(base_url, here)
    scheme = "https" if base_url.startswith("https") else "http"
    on_this_computer = host == "127.0.0.1"
    local = await answers_http(f"{scheme}://127.0.0.1:{port}{path}/models", timeout) if on_this_computer else None
    target = this_computer if on_this_computer else host
    network = await answers_http(f"{scheme}://{target}:{port}{path}/models", timeout) if target else None
    return {"local": local, "network": network, "this_computer": this_computer, "on_this_computer": on_this_computer,
            "suggest_relay": bool(on_this_computer and local and not network)}
