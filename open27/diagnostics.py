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
    """Blink: lights off for 1.5 s, then back exactly as they were."""
    original = await device.body.light_switch()
    if original.get("enabled") is False:
        await device.body.set_light_switch(enabled=True, correlation_id=cid)
        await asyncio.sleep(1.5)
        await device.body.set_light_switch(enabled=False, correlation_id=cid)
    else:
        await device.body.set_light_switch(enabled=False, correlation_id=cid)
        try:
            await asyncio.sleep(1.5)
        finally:
            await device.body.set_light_switch(enabled=True, correlation_id=cid)
    return CommandResult(cid, "completed", {"note": "Lights switched off for 1.5 s, then restored"})


async def _screen(device: Device, cid: str) -> CommandResult:
    """Screen off for 2 s, then back on (only if it was on)."""
    state = await device.body.screen()
    if state.get("on") is False:
        return CommandResult(cid, "failed", None, errors.Conflict("The screen is off; turn it on first").to_dict())
    await device.body.set_screen(False, correlation_id=cid)
    try:
        await asyncio.sleep(2)
    finally:
        await device.body.set_screen(True, correlation_id=cid)
    return CommandResult(cid, "completed", {"note": "Screen off for 2 s, then back on"})


# Contexts that stand out from the character's idle movement, best first.
DISTINCTIVE = ("dance_groove", "spin", "wave", "greet", "happy", "excited", "talk")


async def _animate(device: Device, cid: str) -> CommandResult:
    library = (await device.body.animation_library()).get("entries") or []
    for context in DISTINCTIVE:
        matches = [e for e in library if context in (e.get("contexts") or []) and (e.get("duration_seconds") or 0) <= 12]
        if matches:
            pick = sorted(matches, key=lambda e: e.get("duration_seconds") or 999)[0]
            await device.body.preview_animation(pick["animation_id"], correlation_id=cid)
            return CommandResult(cid, "completed", {"animation_id": pick["animation_id"], "name": pick.get("name"),
                                                    "context": context, "seconds": pick.get("duration_seconds")})
    return CommandResult(cid, "failed", None, errors.Unsupported("No suitable animation in this model's library").to_dict())


async def _expression(device: Device, cid: str) -> CommandResult:
    channels = ((await device.body.expression_bindings()).get("snapshot") or {}).get("channels") or []
    supported = [c["key"] for c in channels if c.get("supported")]
    if not supported:
        return CommandResult(cid, "failed", None,
                             errors.Unsupported("This character has no expression channels with bound morph targets").to_dict())
    await device.body.test_expression(supported[0], 3, correlation_id=cid)
    return CommandResult(cid, "completed", {"channel": supported[0]})


CHECKS: dict[str, Callable[[Device, str], Awaitable[CommandResult]]] = {
    "tone": _tone,
    "roundtrip": _roundtrip,
    "lights": _lights,
    "animate": _animate,
    "screen": _screen,
    "expression": _expression,
}

# Which capabilities a successful check (plus the user's "yes, it worked") confirms.
CHECK_CAPABILITIES: dict[str, list[str]] = {
    "tone": ["voice.playback"],
    "roundtrip": ["voice.capture", "voice.playback"],
    "lights": ["lights.switch"],
    "animate": ["animation.preview"],
    "screen": ["screen.power"],
    "expression": ["expression.test"],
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
