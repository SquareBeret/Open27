# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
#
# Copyright (c) 2026 Square Beret

"""Opt-in, bounded formatting repair for two explicit CODIE maintenance contracts.

No model requests, tool execution or semantic memory decisions live here. Unsupported
schemas and wire formats remain unchanged. Original bodies are never stored here.
"""
from __future__ import annotations

import copy
import json
import time
import uuid
from collections import deque
from typing import Any

import h11

MAX_BYTES = 512 * 1024
MAX_WAIT = 30.0
TOOLS = {"context_apply_memory_actions", "context_apply_background_update"}
MEMORY_KEYS = ("creates", "updates", "deletes")


def _json(text):
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError("Duplicate JSON key")
            result[key] = value
        return result
    return json.loads(text, object_pairs_hook=pairs,
                      parse_constant=lambda value: (_ for _ in ()).throw(ValueError(value)))


def matches(value: Any, schema: Any, depth: int = 0) -> bool:
    """Conservative JSON-schema subset; unknown constraints prohibit repair."""
    if depth > 24 or not isinstance(schema, dict):
        return False
    supported = {"type", "properties", "required", "additionalProperties", "items",
                 "enum", "const", "minItems", "maxItems", "minLength", "maxLength",
                 "minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum",
                 "description", "title", "default", "$schema"}
    if set(schema) - supported:
        return False
    kind = schema.get("type")
    types = {"object": dict, "array": list, "string": str, "boolean": bool,
             "integer": int, "number": (int, float), "null": type(None)}
    if kind not in types or not isinstance(value, types[kind]):
        return False
    if kind in {"integer", "number"} and isinstance(value, bool):
        return False
    if "enum" in schema and not any(type(value) is type(v) and value == v for v in schema["enum"]):
        return False
    if "const" in schema and (type(value) is not type(schema["const"]) or value != schema["const"]):
        return False
    if kind == "object":
        props = schema.get("properties", {})
        if not isinstance(props, dict) or not set(schema.get("required", [])).issubset(value):
            return False
        for key, item in value.items():
            if key in props:
                if not matches(item, props[key], depth + 1):
                    return False
            elif schema.get("additionalProperties", True) is False:
                return False
            elif isinstance(schema.get("additionalProperties"), dict):
                if not matches(item, schema["additionalProperties"], depth + 1):
                    return False
    if kind == "array":
        if not schema.get("minItems", 0) <= len(value) <= schema.get("maxItems", MAX_BYTES):
            return False
        if "items" not in schema or not all(matches(v, schema["items"], depth + 1) for v in value):
            return False
    if kind == "string" and not schema.get("minLength", 0) <= len(value) <= schema.get("maxLength", MAX_BYTES):
        return False
    if kind in {"integer", "number"}:
        for key, fail in (("minimum", lambda n: value < n), ("maximum", lambda n: value > n),
                          ("exclusiveMinimum", lambda n: value <= n), ("exclusiveMaximum", lambda n: value >= n)):
            if key in schema and fail(schema[key]):
                return False
    return True


def _fill_missing(args: Any, name: str, schema: dict):
    """Memory actions only: a missing or null list means 'no change', so it becomes [].

    Needs at least one list present, never touches a present value, and the result
    must match the whole schema; otherwise None.
    """
    if name != "context_apply_memory_actions" or not isinstance(args, dict):
        return None
    if not any(args.get(key) is not None for key in MEMORY_KEYS):
        return None
    props = schema.get("properties", {})
    filled = dict(args)
    for key in MEMORY_KEYS:
        if filled.get(key) is None:
            if not isinstance(props, dict) or not matches([], props.get(key)):
                return None
            filled[key] = []
    return filled if filled != args and matches(filled, schema) else None


def contract(payload: Any):
    if not isinstance(payload, dict) or type(payload.get("stream", False)) is not bool:
        return None
    tools = payload.get("tools")
    if not isinstance(tools, list) or len(tools) != 1 or not isinstance(tools[0], dict) or tools[0].get("type") != "function":
        return None
    tool = tools[0].get("function", {})
    name = tool.get("name")
    choice = payload.get("tool_choice")
    if name not in TOOLS or not (choice == "required" or choice == {"type": "function", "function": {"name": name}}):
        return None
    schema = tool.get("parameters")
    expected = {"creates", "updates", "deletes"} if name == "context_apply_memory_actions" else {"dialogue_state", "rolling_summary"}
    if not isinstance(schema, dict) or schema.get("type") != "object" or not expected.issubset(schema.get("required", [])):
        return None
    return name, schema


def adapt(payload: Any, selected):
    """Return (replacement or None, outcome); invalid output is never guessed."""
    name, schema = selected
    if not isinstance(payload, dict) or payload.get("error"):
        return None, "invalid_response"
    choices = payload.get("choices")
    if not isinstance(choices, list) or len(choices) != 1:
        return None, "ambiguous_choices"
    choice = choices[0]
    message = choice.get("message", {})
    if not isinstance(message, dict) or message.get("role") != "assistant":
        return None, "invalid_message"
    calls = message.get("tool_calls")
    if calls:
        if len(calls) != 1 or calls[0].get("type") != "function" or calls[0].get("function", {}).get("name") != name:
            return None, "invalid_tool_call"
        args = calls[0]["function"].get("arguments")
        try:
            args = _json(args) if isinstance(args, str) else args
        except (ValueError, TypeError):
            return None, "invalid_arguments"
        if matches(args, schema):
            return None, "valid"
        filled = _fill_missing(args, name, schema)
        if filled is None:
            return None, "schema_mismatch"
        result = copy.deepcopy(payload)
        result["choices"][0]["message"]["tool_calls"][0]["function"]["arguments"] = json.dumps(filled, ensure_ascii=False)
        return result, "missing_fields_filled"
    if choice.get("finish_reason") != "stop" or message.get("function_call"):
        return None, "incomplete_response"
    try:
        args = _json(message.get("content", ""))
    except (ValueError, TypeError):
        return None, "not_json"
    reason = "json_arguments"
    if args == [] and name == "context_apply_memory_actions":
        args = {"creates": [], "updates": [], "deletes": []}
        reason = "empty_memory_actions"
    if not matches(args, schema):
        args = _fill_missing(args, name, schema)
        if args is None:
            return None, "schema_mismatch"
        reason = "missing_fields_filled"
    result = copy.deepcopy(payload)
    result["choices"][0]["message"]["content"] = None
    result["choices"][0]["message"]["tool_calls"] = [{
        "id": "call_o27_" + uuid.uuid4().hex, "type": "function",
        "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)}}]
    result["choices"][0]["finish_reason"] = "tool_calls"
    return result, reason


class AdapterSession:
    """Observe requests, and buffer only eligible JSON/SSE responses.

    Preserve original HTTP bytes for all unchanged responses, including chunked
    framing. Parsing failure, timeout, overflow or opt-out releases buffered bytes
    unchanged and disables adaptation for the remainder of that connection.
    """
    def __init__(self, enabled, emit, content, assemble):
        self.enabled, self.emit, self.content = enabled, emit, content
        self.assemble = assemble
        self.requests = deque()
        self.req = h11.Connection(h11.SERVER)
        self.res = h11.Connection(h11.CLIENT)
        self._dummy()
        self.request_body = bytearray()
        self.request_ok = False
        self.request_epoch = False
        self.wire = bytearray()
        self.body = bytearray()
        self.selected = None
        self.headers = []
        self.active = False
        self.waiting_headers = True
        self.adapter_epoch = None
        self.disabled = False
        self.deadline = None
        self.capture_epoch = None
        self.sse = False

    def _dummy(self):
        self.res.send(h11.Request(method="POST", target="/", headers=[("Host", "local")]))
        self.res.send(h11.EndOfMessage())

    def request(self, chunk):
        if self.disabled:
            return
        try:
            self.req.receive_data(chunk)
            while True:
                event = self.req.next_event()
                if event is h11.NEED_DATA or event is h11.PAUSED or isinstance(event, h11.ConnectionClosed):
                    return
                if isinstance(event, h11.Request):
                    headers = dict(event.headers)
                    self.request_epoch = self.enabled()
                    self.request_ok = bool(self.request_epoch and event.method == b"POST" and
                                           event.target.split(b"?", 1)[0].endswith(b"/chat/completions") and
                                           b"json" in headers.get(b"content-type", b"") and
                                           headers.get(b"content-encoding", b"identity") == b"identity")
                    self.request_body.clear()
                elif isinstance(event, h11.Data) and self.request_ok:
                    if len(self.request_body) + len(event.data) <= MAX_BYTES:
                        self.request_body.extend(event.data)
                    else:
                        self.request_ok = False
                        self.request_body.clear()
                elif isinstance(event, h11.EndOfMessage):
                    selected = None
                    if self.request_ok and self.enabled() == self.request_epoch:
                        try:
                            selected = contract(_json(self.request_body))
                        except (ValueError, TypeError, AttributeError):
                            pass
                    self.requests.append((selected, self.request_epoch))
                    if len(self.requests) > 64:
                        self.disabled = True
                        return
                    self.request_body.clear()
                    self.req.send(h11.Response(status_code=200, headers=[("Content-Length", "0")]))
                    self.req.send(h11.EndOfMessage())
                    if self.req.their_state is h11.MUST_CLOSE:
                        return
                    self.req.start_next_cycle()
        except Exception:
            self.disabled = True

    def _report(self, reason, original=None, adapted=None):
        fields = {"kind": "adapter", "phase": "receive", "status": reason,
                  "origin": "Open27 response adapter", "destination": "CODIE",
                  "tool": self.selected[0] if self.selected else ""}
        payload = None
        if self.capture_epoch and self.capture_epoch[0] and self.content() == self.capture_epoch:
            payload = {"original": original, "adapted": adapted}
        try:
            self.emit(fields, payload)
        except Exception:
            pass

    def abandon(self, reason):
        if self.selected:
            self._report(reason)
        result = bytes(self.wire)
        self.wire.clear()
        self.body.clear()
        self.active = False
        self.disabled = True
        self.deadline = None
        return result

    def response(self, chunk):
        if self.disabled:
            return self.abandon("parser_disabled") + chunk if self.wire else chunk
        self.wire.extend(chunk)
        output = bytearray()
        try:
            self.res.receive_data(chunk)
            while True:
                event = self.res.next_event()
                if event is h11.NEED_DATA or event is h11.PAUSED or isinstance(event, h11.ConnectionClosed):
                    break
                if isinstance(event, h11.InformationalResponse):
                    return bytes(output) + self.abandon("unsupported_response")
                if isinstance(event, h11.Response):
                    self.selected, self.adapter_epoch = self.requests.popleft() if self.requests else (None, None)
                    self.waiting_headers = False
                    self.headers = list(event.headers)
                    headers = dict(event.headers)
                    self.capture_epoch = self.content()
                    self.sse = b"text/event-stream" in headers.get(b"content-type", b"")
                    self.active = bool(self.selected and self.enabled() == self.adapter_epoch and bool(self.adapter_epoch) and event.status_code == 200 and
                                       (b"json" in headers.get(b"content-type", b"") or self.sse) and
                                       headers.get(b"content-encoding", b"identity") == b"identity")
                    if self.selected and not self.active:
                        self._report("unsupported_response")
                    self.deadline = time.monotonic() + MAX_WAIT if self.active else None
                    self.body.clear()
                elif isinstance(event, h11.Data) and self.active:
                    self.body.extend(event.data)
                elif isinstance(event, h11.EndOfMessage):
                    trailing = len(self.res.trailing_data[0])
                    boundary = len(self.wire) - trailing
                    original_wire = bytes(self.wire[:boundary])
                    del self.wire[:boundary]
                    replacement = None
                    if self.active and len(self.body) <= MAX_BYTES and len(original_wire) <= MAX_BYTES and self.enabled() == self.adapter_epoch:
                        try:
                            if self.sse:
                                events = []
                                done = False
                                for block in self.body.decode("utf-8").replace("\r\n", "\n").split("\n\n"):
                                    data = "\n".join(line[5:].lstrip() for line in block.splitlines() if line.startswith("data:"))
                                    if data == "[DONE]":
                                        done = True
                                    elif data:
                                        events.append(_json(data))
                                if not done:
                                    raise ValueError("Incomplete SSE")
                                original = self.assemble(events)
                                for key in ("id", "created", "system_fingerprint"):
                                    for item in events:
                                        if isinstance(item, dict) and key in item:
                                            original[key] = item[key]
                                            break
                            else:
                                original = _json(self.body)
                            replacement, reason = adapt(original, self.selected)
                            self._report(reason, original, replacement)
                        except Exception:
                            self._report("invalid_json")
                    elif self.active:
                        self._report("limit_or_disabled")
                    if replacement is not None:
                        if self.sse:
                            replacement.setdefault("id", "chatcmpl-o27-" + uuid.uuid4().hex)
                            replacement.setdefault("created", int(time.time()))
                            replacement["object"] = "chat.completion.chunk"
                            for index, choice in enumerate(replacement["choices"]):
                                choice["index"] = index
                                choice["delta"] = choice.pop("message")
                                for tool_index, tool in enumerate(choice["delta"].get("tool_calls", [])):
                                    tool["index"] = tool_index
                            body = ("data: " + json.dumps(replacement, ensure_ascii=False) + "\n\ndata: [DONE]\n\n").encode("utf-8")
                        else:
                            body = json.dumps(replacement, ensure_ascii=False).encode("utf-8")
                        headers = [(k, v) for k, v in self.headers if k not in {
                            b"content-length", b"transfer-encoding", b"trailer", b"etag", b"content-md5", b"digest"}]
                        headers.append((b"content-length", str(len(body)).encode()))
                        original_wire = b"HTTP/1.1 200 OK\r\n" + b"".join(k + b": " + v + b"\r\n" for k, v in headers) + b"\r\n" + body
                    output.extend(original_wire)
                    self.active = False
                    self.waiting_headers = True
                    self.deadline = None
                    self.selected = None
                    self.body.clear()
                    if self.res.their_state is h11.MUST_CLOSE:
                        return bytes(output) + self.abandon("connection_closed")
                    self.res.start_next_cycle()
                    self._dummy()
            if len(self.wire) > MAX_BYTES or (self.active and self.enabled() != self.adapter_epoch):
                return bytes(output) + self.abandon("limit_or_disabled")
            if not self.active and not self.waiting_headers:
                output.extend(self.wire)
                self.wire.clear()
            return bytes(output)
        except Exception:
            return bytes(output) + self.abandon("unparsed")
