# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
#
# Copyright (c) 2026 Square Beret

"""The device's events WebSocket (``/v1/ws/events``).

From the specification: the server sends ``ready`` first; the client sends
``subscribe`` with the complete set of topics (which replaces any earlier
set); the server answers with ``result`` before any new topic events; after a
reconnect the client must resubscribe and recover state over HTTP.

:class:`EventStream` does all of that. On every reconnect it re-signs the URL,
resubscribes, waits for the result, runs the caller's ``on_recover`` hook,
emits ``connection.recovered``, and only then delivers new device events.

The specification doesn't define the event message envelope. A real device
(observed 2026-11-28) sends ``{"type": <topic>, "data": {...}}``, with
``ready`` and ``result`` frames as described above, and right after
``result`` it sends the current state of each subscribed topic. ``event``
and ``topic`` keys are still accepted as fallbacks.
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Awaitable, Callable, Iterable

from . import errors
from .client import DeviceClient

EVENTS_PATH = "/v1/ws/events"
KNOWN_TOPICS = frozenset({
    "bluetooth_state", "character_model", "chat_history", "chat_turn", "music_audio_route",
    "music_page", "music_playback", "music_source", "music_storage", "music_track_ended",
})
_CONTROL = {"ready", "result", "topic_error", "pong", "ping"}

Connect = Callable[[str], Awaitable[Any]]


@dataclass
class Event:
    """One event, either from the device or from Open27 itself (see HOST_CONTRACT.md)."""

    source: str  # "device" | "open27"
    topic: str
    data: Any = None
    device_id: str = ""
    correlation_id: str | None = None
    at_ms: int = field(default_factory=lambda: int(time.time() * 1000))


async def _default_connect(url: str) -> Any:
    try:
        from websockets.asyncio.client import connect
    except ImportError:  # websockets < 13
        from websockets import connect  # type: ignore[no-redef]
    return await connect(url, max_size=2**22)


def _handshake_status(exc: BaseException) -> int | None:
    response = getattr(exc, "response", None)
    status = getattr(response, "status_code", None) or getattr(exc, "status_code", None)
    return status if isinstance(status, int) else None


class EventStream:
    """Subscribe to device events with automatic reconnect, resubscribe and recovery.

    Iterate with ``async for event in stream``. Stop with :meth:`close` or by
    leaving the loop. Raises :class:`~open27.transport.errors.PairingRevoked`
    if the device refuses the credentials.
    """

    def __init__(
        self,
        client: DeviceClient,
        topics: Iterable[str],
        *,
        on_recover: Callable[[], Awaitable[None]] | None = None,
        connect: Connect | None = None,
        reconnect_delays: tuple[float, ...] = (0.5, 1.0, 2.0, 5.0),
        max_reconnects: int | None = None,
        handshake_timeout: float = 10.0,
        monitor_events: bool = True,
    ) -> None:
        self.client = client
        self.topics = self._check(topics)
        self.on_recover = on_recover
        self._connect = connect or _default_connect
        self.reconnect_delays = reconnect_delays or (1.0,)
        self.max_reconnects = max_reconnects
        self.handshake_timeout = handshake_timeout
        self.monitor_events = monitor_events
        self._socket: Any = None
        self._closed = False

    @staticmethod
    def _check(topics: Iterable[str]) -> list[str]:
        names = list(dict.fromkeys(topics))
        unknown = [t for t in names if t not in KNOWN_TOPICS]
        if unknown:
            raise errors.InvalidRequest(f"Unknown event topics: {unknown}")
        return names

    @property
    def device_id(self) -> str:
        return self.client.credentials.device_id if self.client.credentials else ""

    def _open27(self, topic: str, data: Any = None) -> Event:
        if self.monitor_events:
            self.client.observe({"kind": "event", "phase": "lifecycle", "transport": "websocket",
                                 "topic": topic, "origin": "Open27", "destination": "Open27"})
        return Event("open27", topic, data, device_id=self.device_id)

    async def subscribe(self, topics: Iterable[str]) -> None:
        """Replace the subscribed topics. Takes effect now if connected, else on (re)connect."""
        self.topics = self._check(topics)
        if self._socket is not None:
            await self._send_subscribe(self._socket)

    async def close(self) -> None:
        self._closed = True
        if self._socket is not None:
            try:
                await self._socket.close()
            except Exception:
                pass

    async def _send_subscribe(self, socket: Any) -> str:
        request_id = uuid.uuid4().hex
        await socket.send(json.dumps({"type": "subscribe", "request_id": request_id, "data": {"events": self.topics}}))
        return request_id

    async def _recv(self, socket: Any) -> dict[str, Any]:
        raw = await socket.recv()
        message = json.loads(raw)
        return message if isinstance(message, dict) else {"type": "unknown", "data": message}

    async def _handshake(self, socket: Any) -> None:
        async def run() -> None:
            first = await self._recv(socket)
            if first.get("type") != "ready":
                raise errors.Open27Error(f"Expected 'ready' from the events service, got {first.get('type')!r}")
            request_id = await self._send_subscribe(socket)
            while True:
                message = await self._recv(socket)
                if message.get("type") == "result" and message.get("request_id") in (request_id, None):
                    if message.get("success") is False:
                        raise errors.from_response(400, message)
                    return
        await asyncio.wait_for(run(), self.handshake_timeout)

    def _to_event(self, message: dict[str, Any]) -> Event | None:
        kind = message.get("type") or message.get("event") or message.get("topic")
        if kind == "topic_error":
            return self._open27("topic.error", message.get("data", message))
        if not kind or kind in _CONTROL:
            return None
        data = message.get("data", {k: v for k, v in message.items() if k not in {"type", "event", "topic"}})
        if self.monitor_events:
            self.client.observe({"kind": "event", "phase": "receive", "transport": "websocket", "topic": kind,
                                 "origin": "CODIE", "destination": "Open27"}, data)
        return Event("device", kind, data, device_id=self.device_id)

    async def __aiter__(self) -> AsyncIterator[Event]:
        connected_before = False
        failures = 0
        while not self._closed:
            try:
                socket = await self._connect(self.client.ws_url(EVENTS_PATH))
            except Exception as exc:
                status = _handshake_status(exc)
                if status in (401, 403):
                    yield self._open27("pairing.revoked", {"status": status})
                    raise errors.PairingRevoked("The device refused the stored credentials for events",
                                                status=status, code=getattr(exc, "code", None)) from exc
                failures += 1
                if self.max_reconnects is not None and failures > self.max_reconnects:
                    raise errors.DeviceOffline("Could not connect to the device's events service") from exc
                await asyncio.sleep(self.reconnect_delays[min(failures - 1, len(self.reconnect_delays) - 1)])
                continue

            self._socket = socket
            try:
                await self._handshake(socket)
                failures = 0
                if connected_before:
                    if self.on_recover is not None:
                        await self.on_recover()
                    yield self._open27("connection.recovered", {"topics": list(self.topics)})
                else:
                    yield self._open27("connection.ready", {"topics": list(self.topics)})
                connected_before = True
                while not self._closed:
                    event = self._to_event(await self._recv(socket))
                    if event is not None:
                        yield event
            except (asyncio.CancelledError, GeneratorExit):
                raise
            except errors.Open27Error:
                raise
            except Exception:
                if self._closed:
                    break
                self._socket = None
                yield self._open27("connection.lost")
                failures += 1
                if self.max_reconnects is not None and failures > self.max_reconnects:
                    raise errors.DeviceOffline("Lost the device's events service and could not reconnect")
                await asyncio.sleep(self.reconnect_delays[min(failures - 1, len(self.reconnect_delays) - 1)])
            finally:
                if self._socket is socket and self._closed:
                    try:
                        await socket.close()
                    except Exception:
                        pass
        self._socket = None
