# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
#
# Copyright (c) 2026 Square Beret

"""The relay that lets CODIE reach a server listening on this computer only."""

from __future__ import annotations

import asyncio
import unittest

from open27.provider.relay import RelayManager, check_reachable, relayed_url, split_target


async def _server(handler):
    server = await asyncio.start_server(handler, "127.0.0.1", 0)
    return server, server.sockets[0].getsockname()[1]


async def _echo(reader, writer):
    while data := await reader.read(1024):
        writer.write(data.upper())
        await writer.drain()
    writer.close()


class AddressTests(unittest.TestCase):
    def test_this_computers_addresses_become_loopback(self):
        self.assertEqual(split_target("http://192.168.1.20:11434/v1", {"192.168.1.20"}), ("127.0.0.1", 11434, "/v1"))
        self.assertEqual(split_target("http://localhost:1234/v1/"), ("127.0.0.1", 1234, "/v1"))
        self.assertEqual(split_target("http://10.0.0.5:8080"), ("10.0.0.5", 8080, ""))

    def test_relayed_url_keeps_the_path(self):
        self.assertEqual(relayed_url("http://127.0.0.1:11434/v1", "192.168.1.20", 11435), "http://192.168.1.20:11435/v1")


class RelayTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.upstream, self.port = await _server(_echo)
        self.relays = RelayManager()

    async def asyncTearDown(self):
        await self.relays.close_all()
        self.upstream.close()
        await self.upstream.wait_closed()

    async def test_forwards_both_ways_and_streams(self):
        relay = await self.relays.ensure("svc", listen_host="127.0.0.1", target_host="127.0.0.1",
                                         target_port=self.port, allow={"127.0.0.1"})
        reader, writer = await asyncio.open_connection("127.0.0.1", relay.listen_port)
        for chunk in (b"hello ", b"codie"):  # each piece comes back before the next is sent: nothing is buffered
            writer.write(chunk)
            await writer.drain()
            self.assertEqual(await asyncio.wait_for(reader.readexactly(len(chunk)), 2), chunk.upper())
        writer.close()
        self.assertEqual(relay.connections, 1)
        self.assertEqual((relay.bytes_to_server, relay.bytes_from_server), (11, 11))
        self.assertGreater(relay.info()["last_used_ms"], 0)

    async def test_refuses_addresses_not_on_the_allow_list(self):
        relay = await self.relays.ensure("svc", listen_host="127.0.0.1", target_host="127.0.0.1",
                                         target_port=self.port, allow={"192.168.1.42"})
        reader, writer = await asyncio.open_connection("127.0.0.1", relay.listen_port)
        try:
            writer.write(b"let me in")
            await writer.drain()
            answer = await asyncio.wait_for(reader.read(100), 2)
        except ConnectionError:  # Windows reports the refusal as a reset
            answer = b""
        self.assertEqual(answer, b"")  # closed without an answer
        self.assertEqual((relay.refused, relay.connections), (1, 0))

    async def test_prefers_the_port_after_the_servers_and_moves_on_when_taken(self):
        first = await self.relays.ensure("a", listen_host="127.0.0.1", target_host="127.0.0.1", target_port=self.port, allow=set())
        self.assertEqual(first.listen_port, self.port + 1)
        second = await self.relays.ensure("b", listen_host="127.0.0.1", target_host="127.0.0.1", target_port=self.port, allow=set())
        self.assertEqual(second.listen_port, self.port + 2)

    async def test_same_settings_keep_the_relay_and_close_stops_it(self):
        relay = await self.relays.ensure("svc", listen_host="127.0.0.1", target_host="127.0.0.1", target_port=self.port, allow=set())
        again = await self.relays.ensure("svc", listen_host="127.0.0.1", target_host="127.0.0.1", target_port=self.port,
                                         allow={"127.0.0.1"}, port=relay.listen_port)
        self.assertIs(again, relay)
        self.assertEqual(relay.allow, {"127.0.0.1"})
        self.assertTrue(await self.relays.close("svc"))
        self.assertFalse(relay.server.is_serving())
        for _ in range(20):  # Windows releases a closed listening socket a moment later
            try:
                _, w = await asyncio.open_connection("127.0.0.1", relay.listen_port)
                w.close()
                await asyncio.sleep(0.05)
            except OSError:
                break
        else:
            self.fail("the relay still accepts connections after close")

    async def test_close_does_not_wait_for_a_kept_alive_connection(self):
        """CODIE keeps its connection open; shutdown and restart must not hang on it."""
        relay = await self.relays.ensure("svc", listen_host="127.0.0.1", target_host="127.0.0.1",
                                         target_port=self.port, allow={"127.0.0.1"})
        reader, writer = await asyncio.open_connection("127.0.0.1", relay.listen_port)
        writer.write(b"x")
        await writer.drain()
        await asyncio.wait_for(reader.readexactly(1), 2)
        await asyncio.wait_for(self.relays.close("svc"), 5)  # hung forever before the fix
        writer.close()

    async def test_reachability_spots_a_server_on_this_computer_only(self):
        async def http_ok(reader, writer):
            await reader.read(1024)
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\n{}")
            await writer.drain()
            writer.close()
        server, port = await _server(http_ok)
        try:
            # 192.0.2.1 is a documentation address: nothing answers there, like a LAN address the server ignores
            r = await check_reachable(f"http://127.0.0.1:{port}/v1", "192.0.2.1", timeout=0.5)
            self.assertEqual((r["local"], r["network"], r["suggest_relay"]), (True, False, True))
            r = await check_reachable(f"http://127.0.0.1:{port}/v1", "127.0.0.1", timeout=0.5)
            self.assertEqual((r["local"], r["network"], r["suggest_relay"]), (True, True, False))
        finally:
            server.close()
            await server.wait_closed()
