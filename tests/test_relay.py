# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
#
# Copyright (c) 2026 Square Beret

"""The relay that lets CODIE reach a server listening on this computer only."""

from __future__ import annotations

import asyncio
import unittest
from unittest.mock import AsyncMock, Mock, patch

import json
from collections import deque

from open27.provider.relay import (RelayManager, ReplyCleaner, RequestRewriter, SpeakableText, check_reachable,
                                   llm_metadata, relayed_url, split_target)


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


class LlmMetadataTests(unittest.TestCase):
    """CR18: settings and counts of a model exchange, never its text."""

    def test_a_forced_tool_call_is_a_memory_request(self):
        sent = llm_metadata({"messages": [], "tool_choice": {"type": "function", "function": {"name": "update"}},
                             "reasoning_effort": "low", "max_completion_tokens": 512}, request=True)
        self.assertEqual(sent, {"request_kind": "memory", "reasoning_effort": "low", "max_tokens": 512})
        self.assertEqual(llm_metadata({"messages": [], "reasoning": {"effort": "high"}, "think": False}, request=True),
                         {"request_kind": "conversation", "reasoning_effort": "high", "think": False})
        self.assertEqual(llm_metadata({"model": "x"}, request=True), {}, "not a chat request")

    def test_a_reply_that_spent_its_budget_thinking(self):
        reply = llm_metadata({"choices": [{"finish_reason": "length",
                                           "message": {"content": "", "reasoning": "hmm " * 100}}]}, request=False)
        self.assertEqual(reply, {"finish_reason": "length", "tool_calls": 0, "content_chars": 0, "reasoning_chars": 400})
        tools = llm_metadata({"choices": [{"finish_reason": "tool_calls",
                                           "message": {"content": None, "tool_calls": [{"id": "a"}]}}]}, request=False)
        self.assertEqual(tools["tool_calls"], 1)
        self.assertEqual(llm_metadata("not json", request=False), {})


OFF = lambda: {"reasoning_effort": "none"}  # noqa: E731


def _chat(body: dict, *, path: str = "/v1/chat/completions", chunked: bool = False) -> bytes:
    raw = json.dumps(body).encode()
    if chunked:
        half = len(raw) // 2
        framed = b"%x\r\n%s\r\n%x\r\n%s\r\n0\r\n\r\n" % (half, raw[:half], len(raw) - half, raw[half:])
        return (b"POST " + path.encode() + b" HTTP/1.1\r\nHost: x\r\nContent-Type: application/json\r\n"
                b"Transfer-Encoding: chunked\r\n\r\n" + framed)
    return (b"POST " + path.encode() + b" HTTP/1.1\r\nHost: x\r\nContent-Type: application/json\r\n"
            b"Content-Length: " + str(len(raw)).encode() + b"\r\n\r\n" + raw)


def _split(data: bytes) -> list[tuple[bytes, dict]]:
    """``(head, json body)`` of each request in ``data`` (Content-Length framing)."""
    out = []
    while data:
        head, _, rest = data.partition(b"\r\n\r\n")
        length = int([h.split(b":")[1] for h in head.split(b"\r\n") if h.lower().startswith(b"content-length")][0])
        out.append((head, json.loads(rest[:length]) if length else {}))
        data = rest[length:]
    return out


class RequestRewriterTests(unittest.TestCase):
    """Thinking depth "off": the relay sets reasoning_effort none on CODIE's chat requests, and notes the settings."""

    def run_through(self, data: bytes, options=OFF, step: int = 0) -> tuple[bytes, deque]:
        facts: deque = deque()
        rw = RequestRewriter(options, facts)
        pieces = [data[i:i + step] for i in range(0, len(data), step)] if step else [data]
        return b"".join(rw.feed(p) for p in pieces) + rw.close(), facts

    def test_thinking_off_overrides_codies_choice_and_fixes_the_length(self):
        out, facts = self.run_through(_chat({"model": "qwen3:14b", "messages": [{"role": "user", "content": "hé"}],
                                             "reasoning_effort": "low"}), step=7)
        (head, body), = _split(out)
        self.assertEqual(body["reasoning_effort"], "none")
        self.assertEqual(body["messages"][0]["content"], "hé")
        self.assertEqual(list(facts), [{"request_kind": "conversation", "reasoning_effort": "none", "thinking_off": True,
                                        "codie_reasoning_effort": "low", "length_field": "none"}])

    def test_without_the_setting_the_request_goes_on_as_the_exact_bytes(self):
        req = _chat({"model": "m", "messages": [], "tool_choice": "required", "max_tokens": 300})
        out, facts = self.run_through(req, options=lambda: None, step=5)
        self.assertEqual(out, req)
        self.assertEqual(list(facts), [{"request_kind": "memory", "max_tokens": 300, "length_field": "max_tokens"}])

    def test_chunked_chat_requests_are_rewritten_with_a_length(self):
        out, _ = self.run_through(_chat({"model": "m", "messages": []}, chunked=True), step=3)
        (head, body), = _split(out)
        self.assertNotIn(b"chunked", head.lower())
        self.assertEqual(body["reasoning_effort"], "none")

    def test_other_requests_stream_and_keep_alive_requests_each_get_their_turn(self):
        get = b"GET /v1/models HTTP/1.1\r\nHost: x\r\n\r\n"
        other = b"POST /api/show HTTP/1.1\r\nContent-Type: application/json\r\nContent-Length: 2\r\n\r\n{}"
        data = get + _chat({"model": "m", "messages": []}) + other + _chat({"model": "n", "messages": []})
        out, facts = self.run_through(data, step=11)
        self.assertTrue(out.startswith(get))
        self.assertIn(other, out)
        bodies = [b for h, b in _split(out[len(get):])]
        self.assertEqual([b.get("reasoning_effort") for b in bodies], ["none", None, "none"])
        self.assertEqual([f.get("thinking_off") for f in facts], [None, True, None, True])

    def test_anything_it_cannot_follow_passes_through_untouched(self):
        for data in (b"hello codie",
                     b"POST /v1/chat/completions HTTP/1.1\r\nContent-Type: application/json\r\nExpect: 100-continue\r\n"
                     b"Content-Length: 2\r\n\r\n{}",
                     _chat({"model": "m", "messages": []})[:-3]):  # the connection ended mid-request
            with self.subTest(data=data[:30]):
                self.assertEqual(self.run_through(data, step=4)[0], data)

    def test_a_body_that_is_not_json_goes_on_unchanged(self):
        req = (b"POST /v1/chat/completions HTTP/1.1\r\nContent-Type: application/json\r\nContent-Length: 5\r\n\r\nnope!")
        self.assertEqual(self.run_through(req)[0], req)


class ThinkingOffRelayTests(unittest.IsolatedAsyncioTestCase):
    async def test_the_server_receives_thinking_off_and_the_record_says_so(self):
        got: list[bytes] = []

        async def server(reader, writer):
            got.append(await reader.readuntil(b"\r\n\r\n"))
            length = int([h.split(b":")[1] for h in got[0].split(b"\r\n") if h.lower().startswith(b"content-length")][0])
            got.append(await reader.readexactly(length))
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 2\r\n\r\n{}")
            await writer.drain()
            writer.close()

        upstream, port = await _server(server)
        relays = RelayManager()
        try:
            relay = await relays.ensure("svc", listen_host="127.0.0.1", target_host="127.0.0.1", target_port=port, allow={"127.0.0.1"})
            records: list[dict] = []
            relay.observer = lambda fields, payload=None: records.append(fields)
            relay.request_options = OFF
            reader, writer = await asyncio.open_connection("127.0.0.1", relay.listen_port)
            writer.write(_chat({"model": "qwen3:14b", "messages": [], "reasoning_effort": "high"}))
            await writer.drain()
            reply = await asyncio.wait_for(reader.read(), 3)
            writer.close()
            self.assertTrue(reply.startswith(b"HTTP/1.1 200"))
            self.assertEqual(json.loads(got[1])["reasoning_effort"], "none")
            sent = [r for r in records if r.get("phase") == "send" and r.get("status") == "observed"]
            self.assertEqual(sent[0]["codie_reasoning_effort"], "high")
            self.assertEqual(sent[0]["length_field"], "none")
        finally:
            await relays.close_all()
            upstream.close()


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
        # Adjacent ephemeral ports can belong to unrelated apps on Windows.
        # Control bind availability here; other tests exercise real sockets.
        servers = [Mock(wait_closed=AsyncMock()), Mock(wait_closed=AsyncMock())]
        with patch("open27.provider.relay.asyncio.start_server", new_callable=AsyncMock) as bind:
            bind.side_effect = [servers[0], OSError("address in use"), servers[1]]
            first = await self.relays.ensure("a", listen_host="127.0.0.1", target_host="127.0.0.1", target_port=self.port, allow=set())
            self.assertEqual(first.listen_port, self.port + 1)
            second = await self.relays.ensure("b", listen_host="127.0.0.1", target_host="127.0.0.1", target_port=self.port, allow=set())
            self.assertEqual(second.listen_port, self.port + 2)
            self.assertEqual([call.args[2] for call in bind.call_args_list], [self.port + 1, self.port + 1, self.port + 2])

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


def _sse_reply(pieces: list[str], *, tool: bool = False, crlf: bool = False) -> bytes:
    """A chunked streamed chat reply, one event per piece, like Ollama's."""
    nl = "\r\n\r\n" if crlf else "\n\n"
    events = []
    for piece in pieces:
        delta = ({"tool_calls": [{"index": 0, "function": {"name": "f", "arguments": piece}}]} if tool
                 else {"content": piece})
        events.append("data: " + json.dumps({"choices": [{"index": 0, "delta": delta}]}, ensure_ascii=False) + nl)
    events.append("data: [DONE]" + nl)
    body = b"".join(b"%x\r\n%s\r\n" % (len(e.encode()), e.encode()) for e in events) + b"0\r\n\r\n"
    return b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nTransfer-Encoding: chunked\r\n\r\n" + body


def _read_sse(data: bytes) -> tuple[str, bytes]:
    """The joined content of a chunked SSE reply, and whatever follows it."""
    head, _, rest = data.partition(b"\r\n\r\n")
    body = bytearray()
    while True:
        size_line, _, rest = rest.partition(b"\r\n")
        size = int(size_line, 16)
        if not size:
            rest = rest[2:]
            break
        body += rest[:size]
        rest = rest[size + 2:]
    text = ""
    for block in body.decode().replace("\r\n", "\n").split("\n\n"):
        if block.startswith("data: {"):
            delta = json.loads(block[6:])["choices"][0]["delta"]
            text += delta.get("content") or ""
    return text, rest


class SpeakableTextTests(unittest.TestCase):
    def clean(self, *pieces: str) -> tuple[str, int]:
        t = SpeakableText()
        return "".join(t.feed(p) for p in pieces), t.removed

    def test_emoji_after_the_last_sentence_go_with_the_stray_stop(self):
        self.assertEqual(self.clean("…digital flair.) 🌫️💙."), ("…digital flair.)", 5))

    def test_markdown_markers_and_split_emoji_sequences_go(self):
        text, removed = self.clean("## Hi ", "👋", "! The *Ember", "* Sweep", " 👩\u200d💻 ", "\n\nNext")
        self.assertEqual(text.split(), ["Hi!", "The", "Ember", "Sweep", "Next"])
        self.assertIn("\n\nNext", text)
        self.assertGreater(removed, 0)

    def test_words_and_punctuation_a_voice_needs_are_kept(self):
        line = "I'm \u201cfine\u201d \u2014 really\u2026 5 > 3, isn't it? Caf\u00e9 na\u00efve."
        self.assertEqual(self.clean(line), (line, 0))

    def test_trailing_whitespace_is_held_back(self):
        self.assertEqual(self.clean("Done. ", "😊", "  ")[0], "Done.")


class ReplyCleanerTests(unittest.TestCase):
    def run_through(self, words: list[str], data: bytes, step: int = 0) -> tuple[bytes, list[int]]:
        removed: list[int] = []
        cleaner = ReplyCleaner(deque(words), removed.append)
        pieces = [data[i:i + step] for i in range(0, len(data), step)] if step else [data]
        return b"".join(cleaner.feed(p) for p in pieces) + cleaner.close(), removed

    def test_a_streamed_conversation_reply_is_cleaned_in_any_split(self):
        reply = _sse_reply(["Hello", " there", "! *Ember", " Sweep*", " is on.", " 🌫️", "💙", "."])
        for step in (0, 1, 7, 50):
            with self.subTest(step=step):
                out, removed = self.run_through(["clean"], reply, step)
                text, rest = _read_sse(out)
                self.assertEqual(text, "Hello there! Ember Sweep is on.")
                self.assertEqual(rest, b"")
                self.assertEqual(sum(removed), 7)

    def test_crlf_events_are_cleaned_too(self):
        out, _ = self.run_through(["clean"], _sse_reply(["Hi ", "🔥"], crlf=True))
        self.assertEqual(_read_sse(out)[0], "Hi")

    def test_kept_replies_tool_calls_and_errors_pass_as_the_exact_bytes(self):
        error = b"HTTP/1.1 500 Oops\r\nContent-Type: application/json\r\nContent-Length: 2\r\n\r\n{}"
        for words, reply in ((["keep"], _sse_reply(["Hi 🔥"])), (["clean"], _sse_reply(["*x* 🔥"], tool=True)),
                             (["clean"], error)):
            with self.subTest(reply=reply[:40]):
                out, removed = self.run_through(words, reply, 9)
                self.assertEqual(out, reply)
                self.assertEqual(removed, [])

    def test_keep_alive_replies_each_get_their_own_word(self):
        get = b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 2\r\n\r\n{}"
        data = get + _sse_reply(["One 🔥"]) + _sse_reply(["Two 🔥"]) + _sse_reply(["Three 🔥"])
        out, removed = self.run_through(["keep", "clean", "keep", "clean"], data, 13)
        self.assertTrue(out.startswith(get))
        first, rest = _read_sse(out[len(get):])
        second, rest = _read_sse(rest)
        third, rest = _read_sse(rest)
        self.assertEqual([first, second, third], ["One", "Two \U0001f525", "Three"])
        self.assertEqual(removed, [1, 1])

    def test_a_plain_json_reply_is_cleaned_with_a_new_length(self):
        body = json.dumps({"choices": [{"index": 0, "message": {"role": "assistant", "content": "Sure! 😊"}}]}).encode()
        reply = b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: %d\r\n\r\n%s" % (len(body), body)
        out, removed = self.run_through(["clean"], reply, 5)
        head, _, rest = out.partition(b"\r\n\r\n")
        self.assertEqual(json.loads(rest)["choices"][0]["message"]["content"], "Sure!")
        self.assertIn(b"Content-Length: %d" % len(rest), head)
        self.assertEqual(removed, [1])

    def test_anything_it_cannot_follow_passes_through_untouched(self):
        cut = _sse_reply(["Hi 🔥"])[:-12]  # the connection ended mid-reply
        for words, data in (([], _sse_reply(["Hi 🔥"])), (["clean"], b"garbage"), (["stop"], _sse_reply(["Hi 🔥"]))):
            with self.subTest(data=data[:20]):
                self.assertEqual(self.run_through(words, data, 6)[0], data)
        out, _ = self.run_through(["clean"], cut, 6)
        self.assertIn(b"0\r\n" if False else b"Hi", out)


class PerJobSettingsTests(unittest.TestCase):
    OPTIONS = {"llm": {"reasoning_effort": "none", "temperature": 0.7, "top_p": 0.8, "presence_penalty": 1.5},
               "memory": {"temperature": 0.2}, "speakable": True}

    def run_through(self, data: bytes):
        facts, replies = deque(), deque()
        rw = RequestRewriter(lambda: self.OPTIONS, facts, replies)
        return _split(rw.feed(data) + rw.close()), list(facts), list(replies)

    def test_conversation_requests_get_language_settings_and_a_clean_reply(self):
        (_, body), = self.run_through(_chat({"model": "q", "messages": []}))[0]
        _, facts, replies = self.run_through(_chat({"model": "q", "messages": []}))
        self.assertEqual((body["reasoning_effort"], body["temperature"], body["top_p"], body["presence_penalty"]),
                         ("none", 0.7, 0.8, 1.5))
        self.assertNotIn("frequency_penalty", body)
        self.assertTrue(facts[0]["sampling_set"])
        self.assertEqual(replies, ["clean"])

    def test_memory_requests_get_memory_settings_and_their_replies_are_kept(self):
        out, facts, replies = self.run_through(_chat({"model": "q", "messages": [], "tool_choice": "required",
                                                      "reasoning_effort": "medium"}))
        (_, body), = out
        self.assertEqual((body["reasoning_effort"], body["temperature"]), ("medium", 0.2))
        self.assertNotIn("top_p", body)
        self.assertNotIn("thinking_off", facts[0])
        self.assertEqual(replies, ["keep"])


class SpeakableRelayTests(unittest.IsolatedAsyncioTestCase):
    async def test_codie_hears_a_clean_reply_and_the_record_counts_what_went(self):
        reply = _sse_reply(["All set", "! ", "🌫️💙", "."])

        async def server(reader, writer):
            head = await reader.readuntil(b"\r\n\r\n")
            length = int([h.split(b":")[1] for h in head.split(b"\r\n") if h.lower().startswith(b"content-length")][0])
            await reader.readexactly(length)
            for i in range(0, len(reply), 10):
                writer.write(reply[i:i + 10])
                await writer.drain()
            writer.close()

        upstream, port = await _server(server)
        relays = RelayManager()
        try:
            relay = await relays.ensure("svc", listen_host="127.0.0.1", target_host="127.0.0.1", target_port=port, allow={"127.0.0.1"})
            records: list[dict] = []
            relay.observer = lambda fields, payload=None: records.append(fields)
            relay.request_options = lambda: {"speakable": True}
            reader, writer = await asyncio.open_connection("127.0.0.1", relay.listen_port)
            writer.write(_chat({"model": "qwen3:14b", "messages": [], "stream": True}))
            await writer.drain()
            out = await asyncio.wait_for(reader.read(), 3)
            writer.close()
            self.assertEqual(_read_sse(out)[0], "All set!")
            self.assertEqual([r["removed_chars"] for r in records if r.get("phase") == "cleanup"], [5])
        finally:
            await relays.close_all()
            upstream.close()
