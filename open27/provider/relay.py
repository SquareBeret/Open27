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

Two exceptions to "byte for byte", both set per service:

- Request settings, per job: thinking off (``reasoning_effort: "none"``, the
  same switch ALTHEA uses) and sampling (temperature, top_p, presence and
  frequency penalty). The relay edits only those fields of each chat request,
  using the Language settings for conversation requests and the Memory
  settings for requests with a forced tool call.
- Speakable replies: emoji and markdown markers are removed from the text of
  conversation replies as they stream back, so CODIE's voice never gets a
  piece of a reply without words. Tool calls are never touched.

Relays live in Open27's background service, not in the setup page, so they
keep working with the page closed, and stop when the service stops.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import json
import re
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
SAMPLING_FIELDS = ("temperature", "top_p", "presence_penalty", "frequency_penalty")
JOB_OF_KIND = {"conversation": "llm", "memory": "memory"}


def adjust_request(payload: Any, options: dict[str, Any] | None) -> tuple[bool, dict[str, Any]]:
    """Apply the service's request options to one chat request, in place. ``(changed, facts)``.

    ``options``: ``{"llm": {...}, "memory": {...}}``, the settings for each job; the request's kind picks one
    (``conversation`` -> ``llm``, ``memory`` -> ``memory``). A job's settings may hold ``reasoning_effort``
    (``"none"`` when its thinking is off) and the sampling fields. Top-level ``reasoning_effort`` applies to both.
    The facts are settings, never text, so they are recorded without message capture: ``request_kind``, the
    ``reasoning_effort`` the model receives (and ``codie_reasoning_effort`` when CODIE asked for another),
    ``thinking_off``, the sampling values Open27 set (with ``sampling_set``) and ``length_field``: which reply length
    limit CODIE sent (``max_tokens`` etc.), or ``none``.
    """
    facts = llm_metadata(payload, True)
    if not facts:
        return False, {}
    facts["length_field"] = next((key for key in LENGTH_FIELDS if key in payload), "none")
    options = options or {}
    job = dict(options.get(JOB_OF_KIND.get(facts.get("request_kind"), "llm")) or {})
    if options.get("reasoning_effort") and "reasoning_effort" not in job:
        job["reasoning_effort"] = options["reasoning_effort"]
    changed = False
    effort = job.get("reasoning_effort")
    if effort:
        before = facts.get("reasoning_effort")
        payload["reasoning_effort"] = effort
        if isinstance(payload.get("reasoning"), dict) and "effort" in payload["reasoning"]:
            payload["reasoning"]["effort"] = effort
        facts.update(reasoning_effort=effort, thinking_off=True)
        if before and before != effort:
            facts["codie_reasoning_effort"] = before
        changed = True
    for key in SAMPLING_FIELDS:
        value = job.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            payload[key] = value
            facts[key] = value
            facts["sampling_set"] = True
            changed = True
    return changed, facts


_METHODS = (b"GET ", b"POST ", b"PUT ", b"PATCH ", b"DELETE ", b"HEAD ", b"OPTIONS ")


class RequestRewriter:
    """Follows the HTTP/1 requests CODIE sends through a relay; edits chat requests, streams everything else.

    Only ``POST .../chat/completions`` requests with a JSON body are held until complete (at most ``MAX_BODY``),
    read, edited when the service asks for it, and sent on with a corrected ``Content-Length``; an unchanged
    request is sent on as the exact bytes received. Anything it can't follow (an unusual request, a chunked body it
    doesn't need, ``Expect: 100-continue``, an oversized head or body) turns it off for the rest of the connection:
    from then on bytes pass through untouched. ``facts`` (when given) gets one entry per request, in order, for the
    relay's records. ``replies`` (when given) gets one word per request, in order, for the ``ReplyCleaner``:
    ``clean`` (a conversation request with speakable replies on), ``keep`` or ``stop`` (a reply it can't follow).
    """

    MAX_HEAD = 64 * 1024
    MAX_BODY = 8 * 1024 * 1024

    def __init__(self, options: Any = None, facts: deque[dict[str, Any]] | None = None,
                 replies: deque[str] | None = None):
        self.options = options or (lambda: None)
        self.facts = facts
        self.replies = replies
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

    def _note(self, facts: dict[str, Any], reply: str = "keep") -> None:
        if self.facts is not None:
            self.facts.append(facts)
        if self.replies is not None:
            self.replies.append(reply)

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
        self._note({}, "stop" if method in ("HEAD", "CONNECT") else "keep")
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
        changed, facts, options = False, {}, None
        try:
            options = self.options()
            payload = json.loads(body)
            changed, facts = adjust_request(payload, options)
        except (ValueError, TypeError, AttributeError):
            payload = None
        speakable = isinstance(options, dict) and options.get("speakable") and facts.get("request_kind") == "conversation"
        self._note(facts, "clean" if speakable else "keep")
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


# Pictographs and symbols a voice can't say (emoji, dingbats, arrows-as-pictures), and the invisible characters that
# join or style them. Words, punctuation, curly quotes, dashes and ellipses are kept.
_UNSPEAKABLE = ((0x1F000, 0x1FAFF), (0x2600, 0x27BF), (0x2B00, 0x2BFF), (0x2300, 0x23FF), (0x25A0, 0x25FF),
                (0xFE00, 0xFE0F), (0x200D, 0x200D), (0x20E3, 0x20E3), (0xE0000, 0xE007F),
                (0x3030, 0x3030), (0x303D, 0x303D), (0x3297, 0x3297), (0x3299, 0x3299))
_MARKERS = "*`"
_ENDS = ".!?…)\"\u201d"


def _unspeakable(ch: str) -> bool:
    cp = ord(ch)
    return any(low <= cp <= high for low, high in _UNSPEAKABLE)


class SpeakableText:
    """Removes emoji and markdown markers from a reply that arrives in pieces, keeping what a voice can say.

    Markers: ``*`` and backticks anywhere, ``#`` (and the spaces after it) at the start of a line. Where an emoji is
    removed, the space before it goes when punctuation follows ("Hi 👋!" -> "Hi!") and a stop after a finished sentence
    goes too ("flair.) 🌫️💙." -> "flair.)"). Whitespace at the very end is held back and dropped. ``removed`` counts
    the characters taken out.
    """

    def __init__(self) -> None:
        self.held = ""         # whitespace not sent yet
        self.last = ""         # the last character sent that isn't whitespace
        self.dropped = False   # an emoji was removed since then
        self.line_start = True
        self.heading = False
        self.removed = 0

    def feed(self, text: str) -> str:
        out: list[str] = []
        for ch in text:
            if _unspeakable(ch):
                self.removed += 1
                self.dropped = True
                continue
            if ch in _MARKERS:
                self.removed += 1
                continue
            if ch == "#" and self.line_start:
                self.removed += 1
                self.heading = True
                continue
            if ch.isspace():
                if self.heading and ch == " ":
                    self.removed += 1
                    continue
                self.heading = False
                self.held += ch
                if ch == "\n":
                    self.line_start = True
                continue
            self.heading = False
            if self.dropped and ch in ".!?,;:":
                if self.last and self.last in _ENDS:
                    self.removed += 1 + len(self.held)
                    self.held = ""
                    continue
                self.removed += len(self.held)
                self.held = ""
            out.append(self.held)
            out.append(ch)
            self.held, self.last, self.dropped, self.line_start = "", ch, False, False
        return "".join(out)


class ReplyCleaner:
    """Follows the HTTP/1 replies coming back through a relay and makes conversation replies speakable.

    Works with the ``RequestRewriter``'s ``replies`` words, one per request: a ``clean`` reply that is a streamed
    (``text/event-stream``, chunked) or plain JSON chat completion has the text of each choice cleaned with
    ``SpeakableText``; tool calls, thinking and every other field are untouched, and a streamed reply is never
    held back beyond the event being read. Every other reply passes through as the exact bytes received. Anything
    it can't follow (no word for a reply, an unusual reply, an oversized head) turns it off for the rest of the
    connection. ``report(removed)`` is called after each cleaned reply that had something removed.
    """

    MAX_HEAD = 64 * 1024
    MAX_JSON = 8 * 1024 * 1024

    def __init__(self, replies: deque[str], report: Any = None):
        self.replies = replies
        self.report = report or (lambda removed: None)
        self.buf = bytearray()
        self.mode = "head"   # head | skip (length) | skip_chunked | sse | json | json_chunked | pass
        self.remaining = 0
        self.head = b""
        self.events = bytearray()  # streamed body bytes not yet a whole event
        self.text: dict[int, SpeakableText] = {}

    def feed(self, chunk: bytes) -> bytes:
        if self.mode == "pass":
            return chunk
        self.buf.extend(chunk)
        out = bytearray()
        try:
            while self._step(out):
                pass
        except Exception:
            log.debug("relay reply cleaner gave up", exc_info=True)
            self._give_up(out)
        return bytes(out)

    def close(self) -> bytes:
        out = bytearray()
        self._give_up(out)
        return bytes(out)

    def _give_up(self, out: bytearray) -> None:
        if self.mode in ("json", "json_chunked"):
            out.extend(self.head)
        elif self.mode == "sse" and self.events:
            out.extend(_chunk(bytes(self.events)))  # still inside the reply's chunked framing
        out.extend(self.buf)
        self.buf.clear()
        self.events.clear()
        self.mode = "pass"

    def _step(self, out: bytearray) -> bool:
        if self.mode == "head":
            return self._head(out)
        if self.mode == "skip":
            take = min(self.remaining, len(self.buf))
            out.extend(self.buf[:take])
            del self.buf[:take]
            self.remaining -= take
            if self.remaining:
                return False
            self.mode = "head"
            return bool(self.buf)
        if self.mode in ("skip_chunked", "sse"):
            piece = _next_chunk(self.buf)
            if piece is None:
                return False
            data, used = piece
            raw = bytes(self.buf[:used])
            del self.buf[:used]
            if self.mode == "skip_chunked":
                out.extend(raw)
            elif data is None:  # last chunk: whatever is left, then the end exactly as received
                if self.events:
                    out.extend(_chunk(self._clean_events(bytes(self.events))))
                    self.events.clear()
                out.extend(raw)
                self._finish()
            else:
                self.events.extend(data)
                ready = self._complete_events()
                if ready:
                    out.extend(_chunk(self._clean_events(ready)))
            if data is None:
                self.mode = "head"
            return bool(self.buf)
        if self.mode == "json_chunked":
            parsed = _dechunk(self.buf)
            if parsed is None:
                if len(self.buf) > self.MAX_JSON:
                    self._give_up(out)
                return False
            body, used = parsed
            raw = bytes(self.buf[:used])
            del self.buf[:used]
            self._json(out, body, raw)
            return bool(self.buf)
        if self.mode == "json":
            if len(self.buf) < self.remaining:
                return False
            body = bytes(self.buf[:self.remaining])
            del self.buf[:self.remaining]
            self._json(out, body, body)
            return bool(self.buf)
        return False

    def _head(self, out: bytearray) -> bool:
        if not self.buf:
            return False
        if not self.buf[:5] == b"HTTP/"[:len(self.buf)]:
            self._give_up(out)
            return False
        end = self.buf.find(b"\r\n\r\n")
        if end < 0:
            if len(self.buf) > self.MAX_HEAD:
                self._give_up(out)
            return False
        head = bytes(self.buf[:end + 4])
        lines = head[:-4].decode("latin-1").split("\r\n")
        version, status = lines[0].split(" ", 2)[:2]
        code = int(status)
        headers: dict[str, str] = {}
        for line in lines[1:]:
            name, _, value = line.partition(":")
            headers[name.strip().lower()] = value.strip()
        if 100 <= code < 200 or not self.replies:
            self._give_up(out)
            return False
        word = self.replies.popleft()
        chunked = "chunked" in headers.get("transfer-encoding", "").lower()
        if word == "stop" or ("transfer-encoding" in headers and not chunked):
            self._give_up(out)
            return False
        del self.buf[:end + 4]
        length = int(headers.get("content-length", "0") or 0) if not chunked else 0
        if code in (204, 304):
            out.extend(head)
            return bool(self.buf)
        if not chunked and "content-length" not in headers:  # ends when the connection closes
            out.extend(head)
            self.mode = "pass"
            return False
        mime = headers.get("content-type", "")
        clean = (word == "clean" and code == 200 and version == "HTTP/1.1"
                 and headers.get("content-encoding", "identity") == "identity")
        self.text = {}
        if clean and chunked and "text/event-stream" in mime:
            out.extend(head)
            self.mode = "sse"
        elif clean and "json" in mime and (chunked or length <= self.MAX_JSON):
            self.head = head
            self.mode, self.remaining = ("json_chunked", 0) if chunked else ("json", length)
        else:
            out.extend(head)
            self.mode, self.remaining = ("skip_chunked", 0) if chunked else ("skip", length)
            if self.mode == "skip" and not length:
                self.mode = "head"
        return bool(self.buf)

    def _complete_events(self) -> bytes:
        """Whole events (up to the last blank line) taken from ``events``; the rest stays."""
        lf, crlf = self.events.rfind(b"\n\n"), self.events.rfind(b"\r\n\r\n")
        end = max(lf + 2 if lf >= 0 else 0, crlf + 4 if crlf >= 0 else 0)
        ready = bytes(self.events[:end])
        del self.events[:end]
        return ready

    def _clean_events(self, block: bytes) -> bytes:
        out = bytearray()
        for event in re.split(rb"(?<=\n\n)|(?<=\r\n\r\n)", block):
            if not event:
                continue
            out.extend(self._clean_event(event))
        return bytes(out)

    def _clean_event(self, event: bytes) -> bytes:
        try:
            lines = [line for line in event.decode("utf-8").splitlines() if line]
            data = [line for line in lines if line.startswith("data:")]
            if len(data) != 1 or len(lines) != len(data):
                return event
            payload = json.loads(data[0][5:].strip())
            if not self._clean_choices(payload, "delta"):
                return event
            ending = "\r\n\r\n" if event.endswith(b"\r\n\r\n") else "\n\n"
            return ("data: " + json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + ending).encode("utf-8")
        except (ValueError, UnicodeDecodeError, AttributeError, TypeError):
            return event

    def _clean_choices(self, payload: Any, key: str) -> bool:
        changed = False
        if not isinstance(payload, dict) or not isinstance(payload.get("choices"), list):
            return False
        for position, choice in enumerate(payload["choices"]):
            if not isinstance(choice, dict) or not isinstance(choice.get(key), dict):
                continue
            content = choice[key].get("content")
            if not isinstance(content, str) or not content:
                continue
            index = choice.get("index", position)
            text = self.text.setdefault(index if isinstance(index, int) else position, SpeakableText())
            cleaned = text.feed(content)
            if cleaned != content:
                choice[key]["content"] = cleaned
                changed = True
        return changed

    def _json(self, out: bytearray, body: bytes, raw: bytes) -> None:
        try:
            payload = json.loads(body)
            if self._clean_choices(payload, "message"):
                cleaned = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                out.extend(_with_length(self.head, len(cleaned)))
                out.extend(cleaned)
            else:
                out.extend(self.head)
                out.extend(raw)
        except (ValueError, UnicodeDecodeError):
            out.extend(self.head)
            out.extend(raw)
        self._finish()
        self.head, self.mode = b"", "head"

    def _finish(self) -> None:
        removed = sum(t.removed for t in self.text.values())
        self.text = {}
        if removed:
            try:
                self.report(removed)
            except Exception:
                pass


def _chunk(data: bytes) -> bytes:
    return (format(len(data), "x").encode("ascii") + b"\r\n" + data + b"\r\n") if data else b""


def _next_chunk(buf: bytearray) -> tuple[bytes | None, int] | None:
    """The first chunk of a chunked body in ``buf``: ``(data, bytes used)``, data None for the last chunk (with its
    trailers and blank line); None while it is incomplete."""
    eol = buf.find(b"\r\n")
    if eol < 0:
        return None
    size = int(bytes(buf[:eol]).split(b";", 1)[0].strip() or b"0", 16)
    pos = eol + 2
    if size == 0:
        while True:
            line_end = buf.find(b"\r\n", pos)
            if line_end < 0:
                return None
            if line_end == pos:
                return None, line_end + 2
            pos = line_end + 2
    if len(buf) < pos + size + 2:
        return None
    return bytes(buf[pos:pos + size]), pos + size + 2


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
    request_options: Any = None  # () -> {"llm": {...}, "memory": {...}, "speakable": bool}, see adjust_request
    capture: Any = None  # () -> TrafficCapture or None: records each new connection's bytes while on (CR24)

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
        replies: deque[str] = deque()

        def cleaned(removed: int) -> None:
            if relay.observer:
                relay.observer({"kind": "relay", "transport": "http", "phase": "cleanup", "status": "cleaned",
                                "removed_chars": removed, "origin": "Open27 relay", "destination": peer})
        rewriter = RequestRewriter(relay.request_options, trace.facts if trace else None, replies)
        cleaner = ReplyCleaner(replies, cleaned)
        task = asyncio.current_task()
        if task:
            relay.tasks.add(task)
        capture = relay.capture() if relay.capture else None
        if capture is not None and capture.active():  # traffic capture (CR24): every byte, all four directions
            reader, writer, up_reader, up_writer = capture.wrap(reader, writer, up_reader, up_writer, str(peer))
        try:
            await asyncio.gather(_pipe(reader, up_writer, relay, "bytes_to_server", trace.request if trace else None, adapter, False,
                                       rewriter),
                                 _pipe(up_reader, writer, relay, "bytes_from_server", trace.response if trace else None, adapter, True,
                                       cleaner=cleaner))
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
                rewriter: RequestRewriter | None = None, cleaner: ReplyCleaner | None = None) -> None:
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
            if cleaner is not None:
                rest = cleaner.feed(chunk) if chunk else cleaner.close()
                if chunk:
                    if not rest:
                        continue  # part of a reply being cleaned
                    chunk = rest
                elif rest:
                    writer.write(adapter.response(rest) if adapter else rest)
                    await writer.drain()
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
