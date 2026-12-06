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

One exception to "byte for byte": a service can be set to turn the model's
thinking off. The relay then edits each chat request CODIE sends through it
(``reasoning_effort: "none"``, the same switch ALTHEA uses), and only that.

Relays live in Open27's background service, not in the setup page, so they
keep working with the page closed, and stop when the service stops.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import json
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import h11

from .response_adapter import AdapterSession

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


def llm_metadata(payload: Any, request: bool) -> dict[str, Any]:
    """A few facts about a model request or reply, for evidence of what CODIE asked and what came back.

    Request: ``request_kind`` (``memory`` when a tool call is forced, as in CODIE's background updates, else
    ``conversation``), ``reasoning_effort`` and ``max_tokens`` as sent. Reply: ``finish_reason``, ``tool_calls``,
    ``content_chars`` and ``reasoning_chars`` (thinking returned as ``reasoning_content`` or ``reasoning``).
    Counts and settings only, never text. Only available when the payload was parsed (message capture on).
    """
    if not isinstance(payload, dict):
        return {}
    out: dict[str, Any] = {}
    if request:
        if not isinstance(payload.get("messages"), list) and "input" not in payload:
            return {}
        choice = payload.get("tool_choice")
        out["request_kind"] = "memory" if isinstance(choice, dict) or choice == "required" else "conversation"
        effort = payload.get("reasoning_effort")
        if effort is None and isinstance(payload.get("reasoning"), dict):
            effort = payload["reasoning"].get("effort")
        if isinstance(effort, str):
            out["reasoning_effort"] = effort[:16]
        if isinstance(payload.get("think"), bool):
            out["think"] = payload["think"]
        for key in ("max_tokens", "max_completion_tokens", "max_output_tokens"):
            if isinstance(payload.get(key), int) and not isinstance(payload.get(key), bool):
                out["max_tokens"] = payload[key]
                break
        return out
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        return {}
    first = choices[0]
    message = first.get("message") or first.get("delta") or {}
    if not isinstance(message, dict):
        return {}
    out["finish_reason"] = str(first.get("finish_reason") or "none")[:32]
    out["tool_calls"] = len(message.get("tool_calls") or [])
    out["content_chars"] = len(message.get("content") or "") if isinstance(message.get("content") or "", str) else 0
    thinking = message.get("reasoning_content") or message.get("reasoning") or ""
    out["reasoning_chars"] = len(thinking) if isinstance(thinking, str) else 0
    return out


LENGTH_FIELDS = ("max_tokens", "max_completion_tokens", "max_output_tokens")


def adjust_request(payload: Any, options: dict[str, Any] | None) -> tuple[bool, dict[str, Any]]:
    """Apply the service's request options to one chat request, in place. ``(changed, facts)``.

    ``options`` is ``{"reasoning_effort": "none"}`` when the service's thinking is off, else empty. The facts are
    settings, never text, so they are recorded without message capture: ``request_kind``, the ``reasoning_effort``
    the model receives (and ``codie_reasoning_effort`` when CODIE asked for another), ``thinking_off`` and
    ``length_field``: which reply length limit CODIE sent (``max_tokens`` etc.), or ``none``.
    """
    facts = llm_metadata(payload, True)
    if not facts:
        return False, {}
    facts["length_field"] = next((key for key in LENGTH_FIELDS if key in payload), "none")
    effort = (options or {}).get("reasoning_effort")
    if not effort:
        return False, facts
    before = facts.get("reasoning_effort")
    payload["reasoning_effort"] = effort
    if isinstance(payload.get("reasoning"), dict) and "effort" in payload["reasoning"]:
        payload["reasoning"]["effort"] = effort
    facts.update(reasoning_effort=effort, thinking_off=True)
    if before and before != effort:
        facts["codie_reasoning_effort"] = before
    return True, facts


_METHODS = (b"GET ", b"POST ", b"PUT ", b"PATCH ", b"DELETE ", b"HEAD ", b"OPTIONS ")


class RequestRewriter:
    """Follows the HTTP/1 requests CODIE sends through a relay; edits chat requests, streams everything else.

    Only ``POST .../chat/completions`` requests with a JSON body are held until complete (at most ``MAX_BODY``),
    read, edited when the service asks for it, and sent on with a corrected ``Content-Length``; an unchanged
    request is sent on as the exact bytes received. Anything it can't follow (an unusual request, a chunked body it
    doesn't need, ``Expect: 100-continue``, an oversized head or body) turns it off for the rest of the connection:
    from then on bytes pass through untouched. ``facts`` (when given) gets one entry per request, in order, for the
    relay's records.
    """

    MAX_HEAD = 64 * 1024
    MAX_BODY = 8 * 1024 * 1024

    def __init__(self, options: Any = None, facts: deque[dict[str, Any]] | None = None):
        self.options = options or (lambda: None)
        self.facts = facts
        self.buf = bytearray()
        self.mode = "head"   # head | stream (non-chat body) | hold (chat body) | pass
        self.remaining = 0
        self.head = b""
        self.chunked = False

    def feed(self, chunk: bytes) -> bytes:
        if self.mode == "pass":
            return chunk
        self.buf.extend(chunk)
        out = bytearray()
        try:
            while self._step(out):
                pass
        except Exception:
            log.debug("relay request rewriter gave up", exc_info=True)
            self._give_up(out)
        return bytes(out)

    def close(self) -> bytes:
        """The connection ended: send on whatever is held, unchanged."""
        out = bytearray()
        self._give_up(out)
        return bytes(out)

    def _give_up(self, out: bytearray) -> None:
        if self.mode == "hold":
            out.extend(self.head)
        out.extend(self.buf)
        self.buf.clear()
        self.mode = "pass"

    def _note(self, facts: dict[str, Any]) -> None:
        if self.facts is not None:
            self.facts.append(facts)

    def _step(self, out: bytearray) -> bool:
        """Consume what it can from ``buf`` into ``out``; True to go again."""
        if self.mode == "stream":
            take = min(self.remaining, len(self.buf))
            out.extend(self.buf[:take])
            del self.buf[:take]
            self.remaining -= take
            if self.remaining:
                return False
            self.mode = "head"
            return bool(self.buf)
        if self.mode == "hold":
            return self._hold(out)
        if not any(self.buf[:len(m)] == m[:len(self.buf)] for m in _METHODS):
            self._give_up(out)  # not an HTTP request: never hold it back
            return False
        end = self.buf.find(b"\r\n\r\n")
        if end < 0:
            if len(self.buf) > self.MAX_HEAD:
                self._give_up(out)
            return False
        head = bytes(self.buf[:end + 4])
        lines = head[:-4].decode("latin-1").split("\r\n")
        method, target, _version = lines[0].split(" ", 2)
        headers: dict[str, str] = {}
        for line in lines[1:]:
            name, _, value = line.partition(":")
            headers[name.strip().lower()] = value.strip()
        chunked = "chunked" in headers.get("transfer-encoding", "").lower()
        length = int(headers.get("content-length", "0") or 0) if not chunked else 0
        chat = (method == "POST" and target.split("?", 1)[0].endswith("/chat/completions")
                and "json" in headers.get("content-type", "") and headers.get("content-encoding", "identity") == "identity")
        if "expect" in headers or method == "CONNECT" or "upgrade" in headers or (chunked and not chat) \
                or ("transfer-encoding" in headers and not chunked):
            self._give_up(out)
            return False
        del self.buf[:end + 4]
        if chat:
            self.head, self.chunked, self.remaining = head, chunked, length
            self.mode = "hold"
            return True
        self._note({})
        out.extend(head)
        self.remaining = length
        self.mode = "stream" if length else "head"
        return bool(self.buf)

    def _hold(self, out: bytearray) -> bool:
        if self.chunked:
            parsed = _dechunk(self.buf)
            if parsed is None:
                if len(self.buf) > self.MAX_BODY:
                    self._give_up(out)
                return False
            body, used = parsed
        else:
            if self.remaining > self.MAX_BODY:
                self._give_up(out)
                return False
            if len(self.buf) < self.remaining:
                return False
            body, used = bytes(self.buf[:self.remaining]), self.remaining
        raw = bytes(self.buf[:used])
        del self.buf[:used]
        changed, facts = False, {}
        try:
            payload = json.loads(body)
            changed, facts = adjust_request(payload, self.options())
        except (ValueError, TypeError, AttributeError):
            payload = None
        self._note(facts)
        if changed:
            body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            out.extend(_with_length(self.head, len(body)))
            out.extend(body)
        elif self.chunked:  # unchanged: the exact bytes received
            out.extend(self.head)
            out.extend(raw)
        else:
            out.extend(self.head)
            out.extend(body)
        self.head, self.mode = b"", "head"
        return bool(self.buf)


def _dechunk(buf: bytearray) -> tuple[bytes, int] | None:
    """``(body, bytes used)`` of a complete chunked body at the start of ``buf``; None if it isn't complete yet."""
    body, pos = bytearray(), 0
    while True:
        eol = buf.find(b"\r\n", pos)
        if eol < 0:
            return None
        size = int(bytes(buf[pos:eol]).split(b";", 1)[0].strip() or b"0", 16)
        pos = eol + 2
        if size == 0:
            while True:  # trailers, up to the blank line
                eol = buf.find(b"\r\n", pos)
                if eol < 0:
                    return None
                if eol == pos:
                    return bytes(body), eol + 2
                pos = eol + 2
        if len(buf) < pos + size + 2:
            return None
        body.extend(buf[pos:pos + size])
        pos += size + 2


def _with_length(head: bytes, length: int) -> bytes:
    """``head`` with its body framing replaced by ``Content-Length: length``."""
    lines = head[:-4].split(b"\r\n")
    kept = [lines[0]] + [line for line in lines[1:]
                         if line.split(b":", 1)[0].strip().lower() not in (b"content-length", b"transfer-encoding")]
    kept.append(b"Content-Length: " + str(length).encode("ascii"))
    return b"\r\n".join(kept) + b"\r\n\r\n"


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
    observer: Any = None
    capture_content: Any = None
    adapter_enabled: Any = None
    request_options: Any = None  # () -> {"reasoning_effort": "none"} when the service's thinking is off

    def info(self) -> dict[str, Any]:
        return {"listen": f"{self.listen_host}:{self.listen_port}", "target": f"{self.target_host}:{self.target_port}",
                "allow": sorted(self.allow), "connections": self.connections, "refused": self.refused,
                "bytes_to_server": self.bytes_to_server, "bytes_from_server": self.bytes_from_server,
                "last_used_ms": self.last_used_ms}


class RelayTrace:
    """Passive HTTP/1 observers; never proxy, replay or modify a provider request."""

    def __init__(self, relay: Relay, peer: str):
        self.relay = relay
        self.peer = peer
        self.pending: deque[dict[str, Any]] = deque(maxlen=64)
        self.facts: deque[dict[str, Any]] = deque(maxlen=64)  # from the RequestRewriter, one per request
        self.request = HTTPTrace(self, True)
        self.response = HTTPTrace(self, False)

    def emit(self, fields: dict[str, Any], payload: Any = None) -> None:
        try:
            self.relay.observer({"kind": "relay", "transport": "http", **fields}, payload)
        except Exception:
            pass


class HTTPTrace:
    """Parse a bounded copy of HTTP bytes while the original bytes stream unchanged.

    HTTP/1 JSON and SSE only. Unsupported/encrypted/compressed bodies are omitted.
    h11 handles chunk boundaries, chunked encoding and keepalive message boundaries.
    """

    MAX_BODY = 512 * 1024

    def __init__(self, trace: RelayTrace, request: bool):
        self.trace = trace
        self.is_request = request
        self.conn = h11.Connection(h11.SERVER if request else h11.CLIENT, max_incomplete_event_size=32768)
        self.disabled = False
        self.fields: dict[str, Any] = {}
        self.body = bytearray()
        self.total = 0
        self.truncated = False
        self.mime = ""
        self.epoch: Any = None
        if not request:
            self._dummy_request()

    def _dummy_request(self) -> None:
        self.conn.send(h11.Request(method="POST", target="/", headers=[("Host", "local")]))
        self.conn.send(h11.EndOfMessage())

    @staticmethod
    def assemble_sse(events: list[Any]) -> dict[str, Any]:
        """Join OpenAI deltas so fragmented tool argument JSON can be inspected."""
        choices: dict[int, Any] = {}
        model = None
        for event in events:
            if not isinstance(event, dict):
                continue
            model = event.get("model", model)
            if "error" in event:
                return {"error": event["error"]}
            for choice in event.get("choices", []):
                index = choice.get("index", 0)
                out = choices.setdefault(index, {"message": {"content": ""}, "finish_reason": None})
                message = out["message"]
                delta = choice.get("delta") or choice.get("message") or {}
                for key in ("content", "reasoning_content", "reasoning"):  # Ollama names its thinking "reasoning"
                    if isinstance(delta.get(key), str):
                        message[key] = message.get(key, "") + delta[key]
                if "role" in delta:
                    message["role"] = delta["role"]
                for tool in delta.get("tool_calls", []):
                    tools = message.setdefault("tool_calls", {})
                    entry = tools.setdefault(tool.get("index", 0), {"type": "function", "function": {"name": "", "arguments": ""}})
                    for key in ("name", "arguments"):
                        value = (tool.get("function") or {}).get(key)
                        if isinstance(value, str):
                            entry["function"][key] += value
                if choice.get("finish_reason"):
                    out["finish_reason"] = choice["finish_reason"]
        for choice in choices.values():
            if "tool_calls" in choice["message"]:
                choice["message"]["tool_calls"] = list(choice["message"]["tool_calls"].values())
        return {"model": model, "choices": list(choices.values())}

    def feed(self, chunk: bytes) -> None:
        if self.disabled:
            return
        try:
            self.conn.receive_data(chunk)
            while True:
                event = self.conn.next_event()
                if event is h11.NEED_DATA or event is h11.PAUSED or isinstance(event, h11.ConnectionClosed):
                    return
                if isinstance(event, (h11.Request, h11.Response)):
                    self.body.clear()
                    self.total = 0
                    self.truncated = False
                    self.epoch = self.trace.relay.capture_content() if self.trace.relay.capture_content else (False, None)
                    headers = dict(event.headers)
                    self.mime = headers.get(b"content-type", b"").decode("ascii", "replace")
                    if headers.get(b"content-encoding", b"identity") != b"identity":
                        self.mime = ""
                    target = f"http://{self.trace.relay.target_host}:{self.trace.relay.target_port}"
                    if self.is_request:
                        self.fields = {"operation_id": uuid.uuid4().hex, "endpoint": event.target.decode("ascii", "replace").split("?", 1)[0],
                                       "method": event.method.decode("ascii", "replace"), "origin": self.trace.peer,
                                       "destination": target, "phase": "send"}
                        self.started = time.monotonic()
                        self.trace.pending.append({**self.fields, "started": self.started})
                        self.trace.emit({**self.fields, "status": "started"})
                    else:
                        request = self.trace.pending.popleft() if self.trace.pending else {}
                        self.started = request.pop("started", time.monotonic())
                        self.fields = {**request, "phase": "receive", "origin": target, "destination": self.trace.peer,
                                       "status_code": event.status_code}
                elif isinstance(event, h11.Data):
                    self.total += len(event.data)
                    consent = self.trace.relay.capture_content() if self.trace.relay.capture_content else (False, None)
                    if consent != self.epoch or not consent[0]:
                        self.body.clear()
                        self.epoch = (False, None)  # never capture a partial message after an opt-in
                    elif "json" in self.mime or "text/event-stream" in self.mime:
                        remaining = self.MAX_BODY - len(self.body)
                        self.body.extend(event.data[:remaining])
                        self.truncated |= len(event.data) > remaining
                elif isinstance(event, h11.EndOfMessage):
                    payload = None
                    consent = self.trace.relay.capture_content() if self.trace.relay.capture_content else (False, None)
                    if self.body and consent == self.epoch and consent[0]:
                        try:
                            if "text/event-stream" in self.mime:
                                events = []
                                for block in self.body.decode("utf-8", "replace").replace("\r\n", "\n").split("\n\n"):
                                    data = "\n".join(line[5:].lstrip() for line in block.splitlines() if line.startswith("data:"))
                                    if data and data != "[DONE]":
                                        try:
                                            events.append(json.loads(data))
                                        except ValueError:
                                            self.truncated = True
                                payload = self.assemble_sse(events)
                            else:
                                payload = json.loads(self.body)
                        except (ValueError, UnicodeDecodeError):
                            self.truncated = True
                    facts = self.trace.facts.popleft() if self.is_request and self.trace.facts else {}
                    self.trace.emit({**self.fields, **facts, **llm_metadata(payload, self.is_request),
                                     "bytes": self.total, "truncated": self.truncated,
                                     "model": payload.get("model") if isinstance(payload, dict) else None,
                                     "status": "failed" if self.fields.get("status_code", 200) >= 400 else "observed",
                                     "duration_ms": round((time.monotonic() - self.started) * 1000)}, payload)
                    self.body.clear()
                    if self.is_request:
                        self.conn.send(h11.Response(status_code=200, headers=[("Content-Length", "0")]))
                        self.conn.send(h11.EndOfMessage())
                    if self.conn.our_state is h11.MUST_CLOSE or self.conn.their_state is h11.MUST_CLOSE:
                        return
                    self.conn.start_next_cycle()
                    if not self.is_request:
                        self._dummy_request()
        except Exception as exc:
            self.body.clear()
            self.disabled = True
            self.trace.emit({"phase": "gap", "status": "unparsed", "origin": self.trace.peer,
                             "error_type": type(exc).__name__})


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
        trace = RelayTrace(relay, peer) if relay.observer else None
        adapter = AdapterSession(relay.adapter_enabled, relay.observer or (lambda *args: None),
                                 relay.capture_content or (lambda: (False, None)), HTTPTrace.assemble_sse) if relay.adapter_enabled else None
        rewriter = RequestRewriter(relay.request_options, trace.facts if trace else None)
        task = asyncio.current_task()
        if task:
            relay.tasks.add(task)
        try:
            await asyncio.gather(_pipe(reader, up_writer, relay, "bytes_to_server", trace.request if trace else None, adapter, False,
                                       rewriter),
                                 _pipe(up_reader, writer, relay, "bytes_from_server", trace.response if trace else None, adapter, True))
        finally:
            if task:
                relay.tasks.discard(task)
            for w in (writer, up_writer):
                with contextlib.suppress(Exception):
                    w.close()


async def _forward(data: bytes, writer: asyncio.StreamWriter, relay: Relay | None, counter: str, tap: Any,
                   adapter: Any) -> None:
    """Send on bytes the request rewriter released at the end of a connection."""
    if tap is not None:
        with contextlib.suppress(Exception):
            tap.feed(data)
    if relay is not None:
        setattr(relay, counter, getattr(relay, counter) + len(data))
    if adapter:
        adapter.request(data)
    writer.write(data)
    await writer.drain()


async def _pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, relay: Relay | None = None,
                counter: str = "", tap: Any = None, adapter: Any = None, response: bool = False,
                rewriter: RequestRewriter | None = None) -> None:
    import time

    try:
        while True:
            try:
                if adapter and response and adapter.deadline is not None:
                    chunk = await asyncio.wait_for(reader.read(_BUFFER), max(.001, adapter.deadline - time.monotonic()))
                else:
                    chunk = await reader.read(_BUFFER)
            except asyncio.TimeoutError:
                writer.write(adapter.abandon("timeout"))
                await writer.drain()
                continue
            if rewriter is not None:
                held = rewriter.feed(chunk) if chunk else rewriter.close()
                if chunk and not held:
                    continue  # a chat request still arriving
                if not chunk and held:
                    await _forward(held, writer, relay, counter, tap, adapter)
                chunk = held if chunk else chunk
            if tap is not None:
                try:
                    tap.feed(chunk)
                except Exception:
                    tap = None  # parsing is observational; raw forwarding always continues
            if not chunk:
                if adapter and response:
                    writer.write(adapter.abandon("incomplete_response"))
                    await writer.drain()
                break
            if relay is not None:
                setattr(relay, counter, getattr(relay, counter) + len(chunk))
                relay.last_used_ms = int(time.time() * 1000)
            if adapter:
                if response:
                    chunk = adapter.response(chunk)
                else:
                    adapter.request(chunk)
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
