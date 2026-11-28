# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
#
# Copyright (c) 2026 Square Beret

"""Quick, safe checks used by the setup page's Test step and ``open27 test``.

Each check leaves the device as it found it.
"""

from __future__ import annotations

import asyncio
import io
import math
import struct
import uuid
import wave
from typing import Any, Awaitable, Callable

from .host.api import CommandResult, Device
from .transport import errors


def tone(seconds: float = 0.4, hz: int = 660, volume: float = 0.15, rate: int = 16000) -> bytes:
    """A short sine tone as a WAV file."""
    frames = b"".join(struct.pack("<h", int(volume * 32767 * math.sin(2 * math.pi * hz * i / rate)))
                      for i in range(int(seconds * rate)))
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(frames)
    return buffer.getvalue()


async def _tone(device: Device, cid: str) -> CommandResult:
    result = await device.media.play(tone(), volume=0.4, timeout=15, correlation_id=cid)
    return CommandResult(cid, result.state, {"session_id": result.session_id}, result.error)


async def _roundtrip(device: Device, cid: str) -> CommandResult:
    capture = await device.recorder.record(3, correlation_id=cid)
    result = await device.media.play(capture.audio, "audio/wav", timeout=20, correlation_id=cid)
    return CommandResult(cid, result.state, {"captured_ms": capture.duration_ms}, result.error)


async def _lights(device: Device, cid: str) -> CommandResult:
    projects = await device.body.light_projects()
    if not projects:
        state = await device.body.light_switch()
        return CommandResult(cid, "completed", {"note": "No light projects saved; read the light switch instead", "switch": state})
    await device.body.preview_light(projects[0]["id"], correlation_id=cid)
    try:
        await asyncio.sleep(3)
    finally:
        await device.body.stop_light_preview(correlation_id=cid)
    return CommandResult(cid, "completed", {"project": projects[0].get("name")})


async def _animate(device: Device, cid: str) -> CommandResult:
    talk = sorted(await device.body.find_animations(context="talk"), key=lambda e: e.get("duration_seconds") or 999)
    if not talk:
        return CommandResult(cid, "failed", None, errors.Unsupported("No 'talk' animations on this model").to_dict())
    await device.body.preview_animation(talk[0]["animation_id"], correlation_id=cid)
    return CommandResult(cid, "completed", {"animation_id": talk[0]["animation_id"], "name": talk[0].get("name")})


CHECKS: dict[str, Callable[[Device, str], Awaitable[CommandResult]]] = {
    "tone": _tone,
    "roundtrip": _roundtrip,
    "lights": _lights,
    "animate": _animate,
}


async def run_check(device: Device, name: str, *, correlation_id: str | None = None) -> CommandResult:
    cid = correlation_id or uuid.uuid4().hex
    check = CHECKS.get(name)
    if check is None:
        return CommandResult(cid, "failed", None, errors.InvalidRequest(f"Unknown check {name!r}").to_dict())
    try:
        return await check(device, cid)
    except errors.Open27Error as exc:
        return CommandResult(cid, "failed", None, exc.to_dict())


def summary(result: CommandResult) -> dict[str, Any]:
    return result.to_dict()
