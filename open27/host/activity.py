# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
#
# Copyright (c) 2026 Square Beret

"""Activity log: what the service saw happen, kept across page loads and restarts.

Entries come from the service's own events (``Service.publish``): CODIE's AI service
errors, job health changes, fallbacks, orchestrator changes, routing, tests, CODIE going
offline and back, pairing. Stored as JSON lines next to the settings, capped at
``LIMIT`` entries. Entries carry names, jobs and error text, never keys or audio.
"""

from __future__ import annotations

import json
import os
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any

LIMIT = 500
LEVELS = ("info", "warning", "problem")
JOB_NAMES = {"llm": "Language model", "asr": "Speech recognition", "tts": "CODIE's voice", "vlm": "Vision", "memory": "Memory"}
_SECRET_KEYS = {"api_key", "key", "token", "secret", "verifier", "authorization", "audio_base64", "image_base64"}


def _clean(value: Any) -> Any:
    """Drop anything that looks like a credential or a media payload."""
    if isinstance(value, dict):
        return {k: _clean(v) for k, v in value.items() if str(k).lower() not in _SECRET_KEYS}
    if isinstance(value, list):
        return [_clean(v) for v in value[:20]]
    if isinstance(value, str) and len(value) > 500:
        return value[:500] + "…"
    return value


def describe(event: dict[str, Any]) -> tuple[str, str] | None:
    """(level, message) for an event worth keeping, or None."""
    topic, data = event.get("topic", ""), event.get("data") or {}
    job = JOB_NAMES.get(data.get("job"), data.get("job") or "A job")
    who = data.get("service_name") or "its service"
    if topic == "provider.error":
        where = " · ".join(x for x in (data.get("service_name"), JOB_NAMES.get(data.get("job"), "")) if x)
        return "problem", f"CODIE reported an AI service error{' (' + where + ')' if where else ''}: " \
                          f"{data.get('code') or ''} {data.get('message') or ''}".strip()
    if topic == "route.health":
        state = data.get("state")
        if state == "unreachable":
            return "problem", f"{job}: {who} isn't answering"
        if state == "error":
            return "problem", f"{job}: {data.get('detail') or who + ' had a problem'}"
        if state == "fell_back":
            return "warning", f"{job} moved to CODE27's cloud because {who} stopped answering"
        if state == "ok":
            return "info", f"{job}: {who} answers"
        return None
    if topic == "provider.backend":
        if data.get("services_ignored"):
            names = ", ".join(JOB_NAMES.get(j, j) for j in data.get("jobs") or []) or "its jobs"
            if data.get("reason") and data.get("reason") != "cloud_backend":
                return "warning", f"CODIE's local brain isn't ready ({data['reason']}), so the services chosen for {names} aren't being used"
            return "warning", f"CODIE is on its cloud backend, so the services chosen for {names} aren't being used"
        return "info", "CODIE's local backend is back: the services chosen for its jobs are used again"
    if topic == "history.cleanup":  # CR25: the owner removed messages from CODIE's chat history
        removed, left = data.get("removed", 0), data.get("not_removed", 0)
        text = f"Removed {removed} message{'s' if removed != 1 else ''} from CODIE's recent chat history"
        if left:
            return "warning", f"{text}; {left} couldn't be removed ({data.get('error') or 'CODIE refused'})"
        return "info", text
    if topic == "in_charge.changed":
        who_leads = "your app" if data.get("in_charge") == "app" else "CODIE"
        if data.get("reason") == "app_timeout":
            return "warning", "Your app stopped checking in, so CODIE orchestrates again"
        return "info", f"Orchestrator: {who_leads}"
    if topic == "provider.applied":
        return "info", "New routing applied to CODIE"
    if topic == "provider.restored":
        return "info", "CODIE's original AI settings restored"
    if topic == "command.result":
        command, state = str(data.get("command") or ""), data.get("state")
        error = (data.get("error") or {}).get("message") or state
        if command.startswith("check."):
            name = command[6:]
            if state == "completed":
                return "info", f"Test '{name}' ran"
            return "problem", f"Test '{name}' failed: {error}"
        if state not in ("completed", "accepted"):
            return "warning", f"Command {command} {state}: {error}"
        options = data.get("options") or {}
        if command == "agent.message" and options:
            said = {"speech": "spoken aloud", "retention": f"kept ({options.get('retention')})", "tools": "tools allowed"}
            return "info", "An app messaged CODIE: " + ", ".join(said[k] for k in ("speech", "retention", "tools") if k in options)
        return None
    if topic == "device.paired":
        return "info", f"Paired with {data.get('name') or 'CODIE'}"
    if topic == "device.unpaired":
        return "info", "Unpaired"
    if topic == "device.offline":
        return "problem", "CODIE stopped answering"
    if topic == "device.online":
        return "info", "CODIE answers again"
    if topic == "connection.failed":
        return "warning", f"Lost the event stream from CODIE: {data.get('message') or ''}".strip()
    if topic == "pairing.changed":
        app, state, reason = data.get("app_name") or "Your app", data.get("state"), data.get("reason")
        if state == "pending":
            return "info", f"Asked {app} to pair; waiting for approval in {app}"
        if state == "saved":
            return "info", f"Paired with {app}: " + ("its service was updated" if data.get("replaces") else "service saved")
        if state == "cancelled":
            return "info", f"Pairing with {app} cancelled"
        if state in ("denied", "expired"):
            return "warning", f"Pairing with {app} didn't go through: {reason or state}"
        return "problem", f"Pairing with {app} failed: {reason or 'no reason given'}"
    if topic == "service.started":
        return "info", "Open27 started; entries resume from here"
    return None


class ActivityLog:
    def __init__(self, path: str | os.PathLike[str], *, clock: Any = time.time) -> None:
        self.path = Path(path)
        self.clock = clock
        self._lock = threading.Lock()
        self.entries: deque[dict[str, Any]] = deque(maxlen=LIMIT)
        self._next_id = 1
        self._load()

    def _load(self) -> None:
        if not self.path.exists():
            return
        for line in self.path.read_text(encoding="utf-8").splitlines():
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            self.entries.append(entry)
        if self.entries:
            self._next_id = max(int(e.get("id", 0)) for e in self.entries) + 1

    def record(self, event: dict[str, Any]) -> dict[str, Any] | None:
        described = describe(event)
        if described is None:
            return None
        level, message = described
        with self._lock:
            entry = {"id": self._next_id, "at_ms": int(event.get("at_ms") or self.clock() * 1000),
                     "device_id": event.get("device_id"), "level": level, "topic": event.get("topic"),
                     "message": message, "details": _clean(event.get("data") or {})}
            self._next_id += 1
            self.entries.append(entry)
            self._write(entry)
        return entry

    def _write(self, entry: dict[str, Any]) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(entry, default=str) + "\n")
            # Trim the file once it holds a fifth more than the limit.
            if entry["id"] % 50 == 0 and sum(1 for _ in self.path.open(encoding="utf-8")) > LIMIT * 1.2:
                tmp = self.path.with_suffix(".tmp")
                tmp.write_text("".join(json.dumps(e, default=str) + "\n" for e in self.entries), encoding="utf-8")
                os.replace(tmp, self.path)
        except OSError:
            pass  # the in-memory log still works

    def query(self, *, device_id: str | None = None, level: str | None = None, since: int = 0,
              limit: int = 100) -> list[dict[str, Any]]:
        """Newest first. ``level="problem"`` keeps problems; ``"warning"`` keeps warnings and problems."""
        floor = LEVELS.index(level) if level in LEVELS else 0
        out = []
        for entry in reversed(self.entries):
            if entry["id"] <= since:
                break
            if device_id and entry.get("device_id") not in (device_id, None):
                continue
            if LEVELS.index(entry.get("level", "info")) < floor:
                continue
            out.append(entry)
            if len(out) >= limit:
                break
        return out
