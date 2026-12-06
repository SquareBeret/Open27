# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
#
# Copyright (c) 2026 Square Beret

"""Bounded, local communications journal. Never retain headers or raw media.

Communication callbacks only enqueue sanitized records. A worker owns disk I/O;
slow storage cannot block the device's event loop. Content consent is process-local; the repair switch is saved by the service.
"""
from __future__ import annotations

import json
import queue
import re
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

LIMIT = 500
COVERAGE = "Shows traffic handled by Open27. Direct CODIE internet traffic is not observed."
_META = frozenset({"kind", "phase", "device_id", "origin", "destination", "endpoint", "method", "truncated",
                   "topic", "status", "status_code", "duration_ms", "attempt", "correlation_id",
                   "operation_id", "request_id", "turn_id", "bytes", "error_type", "transport", "model", "tool",
                   # model request/reply facts from the relay (settings and counts, never text)
                   "request_kind", "reasoning_effort", "think", "max_tokens", "finish_reason", "tool_calls",
                   "content_chars", "reasoning_chars", "length_field", "thinking_off", "codie_reasoning_effort",
                   "sampling_set", "temperature", "top_p", "presence_penalty", "frequency_penalty", "removed_chars"})
_CONTENT = frozenset({"original", "adapted", "text", "content", "message", "role", "type", "data", "state", "status",
                      "turn_id", "request_id", "native_state", "error", "code", "success",
                      "messages", "tool_calls", "function", "name", "arguments", "tools",
                      "parameters", "properties", "required", "description", "items", "enum",
                      "tool_choice", "parallel_tool_calls", "allow_parallel", "stream", "model", "choices", "delta", "finish_reason", "events", "reasoning_content",
                      "reasoning", "reasoning_effort", "max_tokens", "max_completion_tokens"})


def safe_text(value: Any, limit: int = 500) -> str:
    text = str(value)
    text = re.sub(r"(?i)\bBearer\s+[^\s\"']+", "Bearer [redacted]", text)
    text = re.sub(r"(?i)((?:api[_-]?key|token|secret|password|authorization|cookie|signature|verifier)[\"']?\s*[=:]\s*[\"']?)[^\s&,;\"']+", r"\1[redacted]", text)
    text = re.sub(r"(?i)data:(?:image|audio)/[^\s\"']+", "[media omitted]", text)
    # Do not retain query values, fragments or userinfo, even inside text.
    text = re.sub(r"https?://[^\s\"'<>]+", lambda m: endpoint(m[0]), text)
    return text[:limit]


def endpoint(value: str) -> str:
    try:
        parts = urlsplit(value)
        if parts.scheme:
            host = parts.hostname or ""
            if ":" in host:
                host = "[" + host + "]"
            netloc = host + (":" + str(parts.port) if parts.port else "")
            return urlunsplit((parts.scheme, netloc, parts.path, "", ""))[:500]
        return parts.path[:500]
    except ValueError:
        return "[invalid endpoint]"


def preview(value: Any, depth: int = 0, schema: bool = False) -> Any:
    if depth > 12:
        return "[depth limit]"
    if isinstance(value, dict):
        return {safe_text(k, 100): preview(v, depth + 1, schema or k in {"parameters", "arguments"})
                for k, v in list(value.items())[:80]
                if (schema or k in _CONTENT) and not re.search(
                    r"(?i)key|token|secret|password|authorization|cookie|signature|verifier|base64|audio|image", k)}
    if isinstance(value, list):
        return [preview(v, depth + 1, schema) for v in value[:40]]
    if isinstance(value, str):
        if schema:
            try:
                return preview(json.loads(value), depth + 1, True)
            except (ValueError, TypeError):
                pass
        return safe_text(value, 2000) + (" [truncated]" if len(value) > 2000 else "")
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return "[omitted]"


class Monitor:
    def __init__(self, path: Path):
        self.path = path
        self.entries: deque[dict[str, Any]] = deque(maxlen=LIMIT)
        self.enabled = True
        self.content = False  # deliberately reset on restart
        self.repair = False
        self.repair_generation = time.time_ns()
        self.dropped = 0
        self.storage_errors = 0
        self.generation = time.time_ns()
        self._next = 1
        self._lock = threading.Lock()
        self._pending: queue.Queue[Any] = queue.Queue(maxsize=1)
        self._closed = False
        self.secrets: set[str] = set()
        try:
            # The writer always bounds the file; also bound reads of damaged files.
            if path.exists() and path.stat().st_size <= 8 * 1024 * 1024:
                for e in json.loads(path.read_text(encoding="utf-8"))[-LIMIT:]:
                    if isinstance(e, dict) and isinstance(e.get("id"), int):
                        self.entries.append(e)
                if self.entries:
                    self._next = self.entries[-1]["id"] + 1
        except (OSError, ValueError, TypeError):
            self.storage_errors += 1
        self._worker = threading.Thread(target=self._write_loop, daemon=True, name="open27-monitor")
        self._worker.start()
        self.record({"kind": "lifecycle", "phase": "started", "origin": "Open27", "destination": "monitor"})

    def _persist(self) -> None:
        try:
            self._pending.put_nowait(True)
        except queue.Full:
            pass  # a pending flush will snapshot the latest in-memory records

    def _write_loop(self) -> None:
        while self._pending.get() is not None:
            try:
                with self._lock:
                    payload = json.dumps(list(self.entries), ensure_ascii=False)
                    generation = self.generation
                self.path.parent.mkdir(parents=True, exist_ok=True)
                tmp = self.path.with_suffix(".tmp")
                tmp.write_text(payload, encoding="utf-8")
                with self._lock:
                    if generation != self.generation:
                        continue
                    tmp.replace(self.path)
            except OSError:
                self.storage_errors += 1

    def record(self, fields: dict[str, Any], payload: Any = None) -> None:
        if not self.enabled or self._closed:
            return
        try:
            e = {k: (safe_text(v) if isinstance(v, str) else v) for k, v in fields.items()
                 if k in _META and (v is None or isinstance(v, (str, int, float, bool)))}
            for key in ("origin", "destination", "endpoint"):
                if key in e and isinstance(e[key], str):
                    e[key] = endpoint(e[key])
            if self.content and payload is not None:
                clean = preview(payload)
                encoded = json.dumps(clean, ensure_ascii=False)
                if len(encoded) <= 12000:
                    e["preview"] = clean
                else:
                    e["preview"] = {"message": encoded[:10000] + " [truncated]"}
                    if isinstance(clean, dict):
                        for key in ("model", "stream", "tool_choice", "parallel_tool_calls", "allow_parallel"):
                            if key in clean:
                                e["preview"][key] = clean[key]
                        if isinstance(clean.get("choices"), list):
                            e["preview"]["completion_summary"] = [
                                {"finish_reason": c.get("finish_reason"),
                                 "tool_names": [str(t.get("function", {}).get("name", ""))[:80]
                                                for t in (c.get("message") or {}).get("tool_calls", [])
                                                if isinstance(t, dict)]}
                                for c in clean["choices"] if isinstance(c, dict)][:8]
                    # Reserve the remaining budget for the text excerpt.
                    details = dict(e["preview"])
                    details.pop("message", None)
                    budget = max(0, 12000 - len(json.dumps(details, ensure_ascii=False)) - 100)
                    e["preview"]["message"] = encoded[:budget] + " [truncated]"
                    e["preview_truncated"] = True
            if self.secrets:
                serialized = json.dumps(e, ensure_ascii=False)
                for secret in self.secrets.copy():
                    serialized = serialized.replace(json.dumps(secret, ensure_ascii=False)[1:-1], "[redacted]")
                e = json.loads(serialized)
            with self._lock:
                e.update(id=self._next, at_ms=int(time.time() * 1000))
                self._next += 1
                self.entries.append(e)
            self._persist()
        except Exception:
            self.dropped += 1

    def configure(self, *, enabled: bool | None = None, content: bool | None = None, repair: bool | None = None) -> None:
        if repair is not None:
            self.repair = repair
            self.repair_generation = time.time_ns()
            self.record({"kind": "lifecycle", "phase": "repair.enabled" if repair else "repair.disabled"})
        if enabled is False:
            self.record({"kind": "lifecycle", "phase": "collection.stopped"})
        if enabled is not None:
            self.enabled = enabled
            self.generation = time.time_ns()
        if content is not None:
            self.content = content
            self.generation = time.time_ns()
        if enabled is True:
            self.record({"kind": "lifecycle", "phase": "collection.started"})
        if content is not None:
            self.record({"kind": "lifecycle", "phase": "content.enabled" if content else "content.disabled"})

    def clear(self) -> None:
        with self._lock:
            self.entries.clear()
            self.generation = time.time_ns()
        self._persist()

    def snapshot(self, *, device_id: str = "", kind: str = "", phase: str = "", since: int = 0,
                 limit: int = LIMIT) -> dict[str, Any]:
        with self._lock:
            rows = [e for e in reversed(self.entries) if e["id"] > since
                    and (not device_id or e.get("device_id") in (device_id, None, ""))
                    and (not kind or e.get("kind") == kind) and (not phase or e.get("phase") == phase)]
            return {"entries": rows[:limit], "enabled": self.enabled, "content": self.content, "repair": self.repair,
                    "limit": LIMIT, "dropped": self.dropped, "storage_errors": self.storage_errors,
                    "generation": str(self.generation), "coverage": COVERAGE,
                    "oldest_id": self.entries[0]["id"] if self.entries else self._next,
                    "history_gap": bool(since and self.entries and since < self.entries[0]["id"] - 1)}

    def close(self) -> None:
        if self._closed:
            return
        self.record({"kind": "lifecycle", "phase": "stopped"})
        self._closed = True
        try:
            self._pending.put(None, timeout=1)
        except queue.Full:
            return  # a stalled disk must not stall shutdown indefinitely
        self._worker.join(timeout=2)
