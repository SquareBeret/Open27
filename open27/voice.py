# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
#
# Copyright (c) 2026 Square Beret

"""Body mode voice: push-to-talk capture from the device microphone, and
playback of host audio (or images and video) through media sessions.

Capture (``voice_clone/device_record``): at most 30 seconds; the WAV comes
back once, as base64, from ``stop``; unclaimed audio expires after 5 minutes.
If the ``stop`` response is lost, the audio is gone. Open27 reports a failed
capture and never starts a new recording on its own.

Playback (``media/sessions``): a multipart upload of the file plus a JSON
``request`` part. ``POST`` returning 202 only means accepted; Open27 follows
the session until it reaches a final state and reports ``completed``,
``cancelled``, ``failed`` or ``unknown`` (see Documentation/HOST_CONTRACT.md).
"""

from __future__ import annotations

import asyncio
import base64
import json
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable

from .transport import errors
from .transport.client import DeviceClient

RECORD_LIMIT_SECONDS = 30
_RECORD = "/data/user/voice_clone/device_record"
_MEDIA = "/data/user/media/sessions"
# Images and video need a layout: percentages of the screen, plus how the picture fits (contain, cover, stretch).
FULL_SCREEN: dict[str, Any] = {"x_percent": 0, "y_percent": 0, "width_percent": 100, "height_percent": 100, "fit": "contain"}


class CaptureFailed(errors.Open27Error):
    """No audio could be retrieved for a capture."""

    kind = "device"


@dataclass
class Capture:
    audio: bytes
    audio_format: str
    duration_ms: int | None
    session_id: str
    correlation_id: str

    def save(self, path: str | Path) -> Path:
        path = Path(path)
        path.write_bytes(self.audio)
        return path


class Recorder:
    """Push-to-talk capture from the device microphone."""

    def __init__(self, client: DeviceClient, *, sleep: Callable[[float], Awaitable[None]] = asyncio.sleep) -> None:
        self.client = client
        self._sleep = sleep

    async def start(self, *, correlation_id: str | None = None) -> dict[str, Any]:
        """Start recording (the device shows a recording indicator)."""
        return (await self.client.post(f"{_RECORD}/start", correlation_id=correlation_id)).data or {}

    async def state(self) -> dict[str, Any]:
        """Recording metadata only, never audio."""
        return (await self.client.get(f"{_RECORD}/state")).data or {}

    async def stop(self, *, correlation_id: str | None = None) -> Capture:
        """Stop and collect the audio. Delivered once; a second stop returns nothing."""
        correlation_id = correlation_id or uuid.uuid4().hex
        try:
            result = await self.client.post(f"{_RECORD}/stop", correlation_id=correlation_id)
        except errors.RequestTimeout as exc:
            raise CaptureFailed(
                "The stop response was lost, so the recording can't be recovered. No new recording was started.",
                code="CAPTURE_LOST", correlation_id=correlation_id,
            ) from exc
        data = result.data or {}
        encoded = data.get("audio_base64")
        if not encoded:
            reason = data.get("error_message") or "No audio was returned; it may already have been collected or expired."
            raise CaptureFailed(reason, code="NO_AUDIO", correlation_id=correlation_id, details=data)
        return Capture(
            audio=base64.b64decode(encoded),
            audio_format=data.get("audio_format") or "wav",
            duration_ms=data.get("duration_ms"),
            session_id=data.get("session_id") or "",
            correlation_id=correlation_id,
        )

    async def record(self, seconds: float, *, correlation_id: str | None = None) -> Capture:
        """Record for ``seconds`` (capped at 30) and return the audio."""
        correlation_id = correlation_id or uuid.uuid4().hex
        await self.start(correlation_id=correlation_id)
        await self._sleep(max(0.0, min(float(seconds), RECORD_LIMIT_SECONDS)))
        return await self.stop(correlation_id=correlation_id)


@dataclass
class PlaybackResult:
    """Outcome of a media session. ``state`` follows HOST_CONTRACT.md."""

    state: str  # accepted | completed | cancelled | failed | unknown
    correlation_id: str
    session_id: str | None = None
    session: dict[str, Any] | None = None
    error: dict[str, Any] | None = None


def build_multipart(request: dict[str, Any], data: bytes, content_type: str, filename: str) -> tuple[bytes, str]:
    """Encode the ``request`` JSON part and the ``file`` part. Returns (body, content-type header)."""
    boundary = "open27-" + uuid.uuid4().hex
    request_part = (
        f'--{boundary}\r\nContent-Disposition: form-data; name="request"\r\n'
        f"Content-Type: application/json\r\n\r\n"
    ).encode() + json.dumps(request, separators=(",", ":")).encode() + b"\r\n"
    file_part = (
        f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{filename}"\r\n'
        f"Content-Type: {content_type}\r\n\r\n"
    ).encode() + data + b"\r\n"
    return request_part + file_part + f"--{boundary}--\r\n".encode(), f"multipart/form-data; boundary={boundary}"


def _final_state(session: dict[str, Any], cancelled: bool) -> str | None:
    state = session.get("state")
    if state == "completed":
        return "completed"
    if state == "failed":
        return "failed"
    if state == "closed":
        reason = str(session.get("close_reason") or "").lower()
        if cancelled or any(word in reason for word in ("cancel", "client", "delete", "request")):
            return "cancelled"
        if any(word in reason for word in ("complete", "finish", "ended", "duration")):
            return "completed"
        return "unknown"
    return None


_EXTENSIONS = {"audio/wav": "wav", "audio/mpeg": "mp3", "image/png": "png", "image/jpeg": "jpg", "video/mp4": "mp4"}


class Media:
    """Play host audio, images or video on the device through media sessions."""

    def __init__(
        self,
        client: DeviceClient,
        *,
        poll_interval: float = 0.25,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.client = client
        self.poll_interval = poll_interval
        self._sleep = sleep
        self._cancelled: set[str] = set()

    async def capabilities(self) -> dict[str, Any]:
        return (await self.client.get("/data/user/media/capabilities")).data or {}

    async def sessions(self) -> dict[str, Any]:
        """Current sessions, channels and canvas (includes ``visual_unavailable_reason`` when the screen is busy)."""
        return (await self.client.get(_MEDIA)).data or {}

    async def play(
        self,
        data: bytes,
        content_type: str = "audio/wav",
        *,
        filename: str | None = None,
        volume: float | None = None,
        muted: bool | None = None,
        loop: bool = False,
        start_position_ms: int | None = None,
        layout: dict[str, Any] | None = None,
        max_duration_ms: int | None = None,
        replace: bool = False,
        wait: bool = True,
        timeout: float | None = None,
        correlation_id: str | None = None,
    ) -> PlaybackResult:
        """Upload ``data`` and play it. With ``wait`` (default) follow it to a final state."""
        correlation_id = correlation_id or uuid.uuid4().hex
        playback: dict[str, Any] = {"loop": loop}
        if volume is not None:
            playback["volume"] = max(0.0, min(1.0, float(volume)))
        if muted is not None:
            playback["muted"] = muted
        if start_position_ms is not None:
            playback["start_position_ms"] = start_position_ms
        kind = content_type.split("/", 1)[0]
        request: dict[str, Any] = {
            "request_id": correlation_id[:128],
            "conflict_policy": "replace" if replace else "reject",
        }
        if kind != "image":  # CODIE refuses playback settings for a still image ("images do not accept playback")
            request["playback"] = playback
        if layout is None and kind in ("image", "video"):
            layout = FULL_SCREEN  # CODIE refuses images and video without one ("layout is required")
        if layout is not None:
            request["layout"] = layout
        if max_duration_ms is not None:
            request["max_duration_ms"] = max_duration_ms
        name = filename or f"open27.{_EXTENSIONS.get(content_type, 'bin')}"
        body, header = build_multipart(request, data, content_type, name)
        result = await self.client.post(
            _MEDIA, content=body, content_type=header,
            payload_mode=self.client.profile.payload_multipart, correlation_id=correlation_id,
        )
        session = result.data or {}
        session_id = session.get("session_id")
        if not session_id:
            return PlaybackResult("unknown", correlation_id, None, session, {"message": "No session ID returned"})
        final = _final_state(session, False)
        if final or not wait:
            return PlaybackResult(final or "accepted", correlation_id, session_id, session, session.get("error"))
        return await self.wait(session_id, correlation_id=correlation_id, timeout=timeout)

    async def show_image(
        self,
        data: bytes,
        content_type: str = "image/png",
        *,
        seconds: float | None = None,
        layout: dict[str, Any] | None = None,
        correlation_id: str | None = None,
    ) -> PlaybackResult:
        """Show an image on the screen (replacing any current visual). Returns once accepted."""
        return await self.play(
            data, content_type, layout=layout, replace=True, wait=False, correlation_id=correlation_id,
            max_duration_ms=int(seconds * 1000) if seconds else None,
        )

    async def session(self, session_id: str) -> dict[str, Any]:
        return (await self.client.get(f"{_MEDIA}/{session_id}")).data or {}

    async def wait(self, session_id: str, *, correlation_id: str | None = None, timeout: float | None = None) -> PlaybackResult:
        """Poll until the session ends. A session that disappears is ``unknown``; a timeout leaves it ``accepted``."""
        correlation_id = correlation_id or uuid.uuid4().hex
        loop = asyncio.get_running_loop()
        deadline = None if timeout is None else loop.time() + timeout
        last: dict[str, Any] | None = None
        while True:
            try:
                last = await self.session(session_id)
            except errors.Unsupported:  # 404: the session vanished without a final state we saw
                return PlaybackResult("unknown", correlation_id, session_id, last,
                                      {"message": "The session disappeared before a final state was observed"})
            final = _final_state(last, session_id in self._cancelled)
            if final:
                return PlaybackResult(final, correlation_id, session_id, last, last.get("error"))
            if deadline is not None and loop.time() >= deadline:
                return PlaybackResult("accepted", correlation_id, session_id, last)
            await self._sleep(self.poll_interval)

    async def cancel(self, session_id: str, *, correlation_id: str | None = None) -> PlaybackResult:
        """Close a session. Reported as ``cancelled`` unless it had already finished."""
        correlation_id = correlation_id or uuid.uuid4().hex
        self._cancelled.add(session_id)
        try:
            session = (await self.client.delete(f"{_MEDIA}/{session_id}", correlation_id=correlation_id)).data or {}
        except errors.Unsupported:
            return PlaybackResult("unknown", correlation_id, session_id, None,
                                  {"message": "The session no longer exists"})
        state = session.get("state")
        final = "completed" if state == "completed" else "failed" if state == "failed" else "cancelled"
        return PlaybackResult(final, correlation_id, session_id, session, session.get("error"))

    async def control(self, session_id: str, action: str, *, correlation_id: str | None = None, **fields: Any) -> dict[str, Any]:
        """``pause``, ``resume``, ``seek`` (position_ms), ``set_volume`` (volume), ``set_muted`` (muted), ``set_layout`` (layout)."""
        correlation_id = correlation_id or uuid.uuid4().hex
        body = {"request_id": correlation_id[:128], "action": action, **fields}
        return (await self.client.post(f"{_MEDIA}/{session_id}/actions", json=body, correlation_id=correlation_id)).data or {}
