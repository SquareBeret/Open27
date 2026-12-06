# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
#
# Copyright (c) 2026 Square Beret

"""Traffic capture (CR24): exact bytes of relayed connections, switched on and off, capped, reviewed, deleted."""

from __future__ import annotations

import asyncio
import json
import tempfile
import time
import unittest
from pathlib import Path

from open27.provider.relay import RelayManager
from open27.provider.relay_capture import TrafficCapture, build_review

REQUEST = json.dumps({"model": "qwen3:14b", "stream": False, "messages": [
    {"role": "system", "content": "You are a robot."}, {"role": "user", "content": "What are your lights doing?"}]}).encode()
REPLY_BODY = json.dumps({"choices": [{"message": {"role": "assistant", "content": "They glow teal."},
                                      "finish_reason": "stop"}]}).encode()


def _request() -> bytes:
    return (b"POST /v1/chat/completions HTTP/1.1\r\nHost: x\r\nContent-Type: application/json\r\nContent-Length: "
            + str(len(REQUEST)).encode() + b"\r\n\r\n" + REQUEST)


async def _server(reader, writer):
    head = await reader.readuntil(b"\r\n\r\n")
    length = int([h.split(b":")[1] for h in head.split(b"\r\n") if h.lower().startswith(b"content-length")][0])
    await reader.readexactly(length)
    writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: " + str(len(REPLY_BODY)).encode()
                 + b"\r\n\r\n" + REPLY_BODY)
    await writer.drain()
    writer.close()


class CaptureRelayTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.on = False
        self.capture = TrafficCapture(Path(self.tmp.name) / "capture", lambda: self.on)
        self.upstream = await asyncio.start_server(_server, "127.0.0.1", 0)
        self.relays = RelayManager()
        self.relay = await self.relays.ensure("svc", listen_host="127.0.0.1", target_host="127.0.0.1",
                                              target_port=self.upstream.sockets[0].getsockname()[1], allow={"127.0.0.1"})
        self.relay.capture = lambda: self.capture

    async def asyncTearDown(self):
        await self.relays.close_all()
        self.upstream.close()
        await self.upstream.wait_closed()
        self.capture.close()
        self.tmp.cleanup()

    async def talk(self) -> bytes:
        reader, writer = await asyncio.open_connection("127.0.0.1", self.relay.listen_port)
        writer.write(_request())
        await writer.drain()
        reply = await asyncio.wait_for(reader.read(), 3)
        writer.close()
        await asyncio.sleep(0.05)  # let the relay finish the connection
        return reply

    async def test_off_writes_nothing(self):
        reply = await self.talk()
        self.assertTrue(reply.startswith(b"HTTP/1.1 200"))
        self.capture.flush()
        self.assertFalse((Path(self.tmp.name) / "capture").exists())
        self.assertEqual(self.capture.status()["bytes"], 0)

    async def test_on_records_each_direction_byte_for_byte(self):
        self.on = True
        reply = await self.talk()
        entries = self.capture.entries()
        joined = {d: "".join(e["data"] for e in entries if e["dir"] == d).encode("latin-1")
                  for d in ("from_codie", "to_server", "from_server", "to_codie")}
        self.assertEqual(joined["from_codie"], _request())
        self.assertEqual(joined["to_server"], _request())  # nothing to change in this request
        self.assertEqual(joined["to_codie"], reply)
        self.assertEqual(joined["from_server"], reply)
        self.assertTrue(entries[0]["dir"] == "open" and entries[0]["data"] == "peer 127.0.0.1")
        self.assertTrue(any(e["dir"].endswith("_eof") for e in entries))
        page = self.capture.review_html()
        self.assertIn("What are your lights doing?", page)
        self.assertIn("They glow teal.", page)
        self.assertIn("passed on unchanged, byte for byte", page)

    async def test_switching_off_stops_new_connections_and_delete_removes_everything(self):
        self.on = True
        await self.talk()
        self.on = False
        before = self.capture.status()["bytes"]
        await self.talk()
        self.assertEqual(self.capture.status()["bytes"], before)
        self.assertEqual(self.capture.delete_all(), 1)
        self.assertEqual(self.capture.status()["bytes"], 0)
        self.assertEqual(self.capture.entries(), [])


class CaptureLimitTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.folder = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_stops_at_the_cap_and_says_so_until_deleted(self):
        capture = TrafficCapture(self.folder, lambda: True, day_cap=400, total_cap=1000)
        for _ in range(10):
            capture.record("c1", "from_codie", b"x" * 50)
        status = capture.status()
        capture.close()
        self.assertTrue(status["full"])
        self.assertLessEqual(status["bytes"], 400)
        self.assertFalse(capture.active())
        capture.delete_all()
        self.assertTrue(capture.active())

    def test_old_days_are_removed_when_a_new_day_starts(self):
        old = (self.folder / time.strftime("%Y%m%d", time.localtime(time.time() - 10 * 86400))).with_suffix(".jsonl")
        recent = (self.folder / time.strftime("%Y%m%d", time.localtime(time.time() - 2 * 86400))).with_suffix(".jsonl")
        old.write_text("{}\n")
        recent.write_text("{}\n")
        capture = TrafficCapture(self.folder, lambda: True, keep_days=7)
        capture.record("c1", "from_codie", b"hello")
        capture.flush()
        capture.close()
        self.assertFalse(old.exists())
        self.assertTrue(recent.exists())

    def test_review_of_a_streamed_memory_request(self):
        t = time.time()
        req = json.dumps({"tool_choice": "required", "messages": [{"role": "user", "content": "remember teal"}]})
        sse = 'data: {"choices":[{"delta":{"content":"Hi"}}]}\n\ndata: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\n'
        chunk = f"{len(sse):x}\r\n{sse}\r\n0\r\n\r\n"
        entries = [{"t": t, "conn": "a", "dir": "open", "data": "peer 192.168.1.5"},
                   {"t": t, "conn": "a", "dir": "from_codie", "data": f"POST / HTTP/1.1\r\nAuthorization: Bearer sk-secret\r\nContent-Length: {len(req)}\r\n\r\n" + req},
                   {"t": t + 1, "conn": "a", "dir": "to_codie",
                    "data": "HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nTransfer-Encoding: chunked\r\n\r\n" + chunk}]
        page = build_review(entries)
        self.assertIn("memory", page)
        self.assertIn("remember teal", page)
        self.assertIn("Streamed pieces (1)", page)
        self.assertIn("finish_reason=stop", page)
        self.assertNotIn("sk-secret", page)
        self.assertIn("Authorization: (hidden on this page)", page)

    def test_several_requests_on_one_connection_get_a_card_each(self):
        def post(body):
            body = json.dumps(body)
            return f"POST /v1/chat/completions HTTP/1.1\r\nContent-Length: {len(body)}\r\n\r\n{body}"

        def reply(content):
            sse = 'data: {"choices":[{"delta":{"content":"' + content + '"},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n'
            return f"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nTransfer-Encoding: chunked\r\n\r\n{len(sse):x}\r\n{sse}\r\n0\r\n\r\n"
        memory = post({"tool_choice": "required", "tools": [{"function": {"name": "context_apply_memory_actions"}}],
                       "messages": [{"role": "user", "content": "first ask"}]})
        chat = post({"messages": [{"role": "user", "content": "second ask"}]})
        t = 1000.0
        entries = [{"t": t, "conn": "k", "dir": "open", "data": "peer 10.0.0.2"},
                   {"t": t, "conn": "k", "dir": "from_codie", "data": memory},
                   {"t": t + 15, "conn": "k", "dir": "to_codie", "data": reply("one")},
                   {"t": t + 20, "conn": "k", "dir": "from_codie", "data": chat},
                   {"t": t + 22, "conn": "k", "dir": "to_codie", "data": reply("two")}]
        page = build_review(entries)
        self.assertIn("2 requests", page)
        self.assertIn("request 1 of 2", page)
        self.assertIn("memory (context_apply_memory_actions)", page)
        self.assertIn("request 2 of 2", page)
        self.assertIn("first reply byte +15.0s", page)
        self.assertIn("first reply byte +2.0s", page, "timed from its own request, not the connection")
        second = page[page.index("request 2 of 2"):]
        self.assertIn("second ask", second)
        self.assertNotIn("one", second.split("Reply as CODIE received it")[1].split("</blockquote>")[0])
        self.assertIn("server side not recorded", page)


if __name__ == "__main__":
    unittest.main()
