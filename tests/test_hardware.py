# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
#
# Copyright (c) 2026 Square Beret

"""Opt-in checks against a real, already-paired device.

Skipped unless enabled. Each level needs its own switch:

    OPEN27_HARDWARE=1          read-only checks (no changes to the device)
    OPEN27_HARDWARE_WRITES=1   reversible writes (each value is put back)
    OPEN27_HARDWARE_AUDIBLE=1  plays a short, quiet tone
    OPEN27_HARDWARE_VISIBLE=1  previews an animation, a morph and an expression

    OPEN27_DEVICE_ID=<id>      which paired device to use (default: the only one)

Run:  pytest -m hardware -v -s
"""

from __future__ import annotations

import asyncio
import io
import json
import math
import os
import struct
import wave

import pytest

from open27.body import Body
from open27.capabilities import capability_report
from open27.credentials import CredentialStore
from open27.proactive import ProactiveControl
from open27.transport.client import DeviceClient
from open27.transport.events import EventStream
from open27.voice import Media

pytestmark = pytest.mark.hardware

ENABLED = os.environ.get("OPEN27_HARDWARE") == "1"
WRITES = ENABLED and os.environ.get("OPEN27_HARDWARE_WRITES") == "1"
AUDIBLE = ENABLED and os.environ.get("OPEN27_HARDWARE_AUDIBLE") == "1"
VISIBLE = ENABLED and os.environ.get("OPEN27_HARDWARE_VISIBLE") == "1"

needs_device = pytest.mark.skipif(not ENABLED, reason="set OPEN27_HARDWARE=1 to run real-device checks")
needs_writes = pytest.mark.skipif(not WRITES, reason="set OPEN27_HARDWARE_WRITES=1 for reversible writes")
needs_audible = pytest.mark.skipif(not AUDIBLE, reason="set OPEN27_HARDWARE_AUDIBLE=1 to play a tone")
needs_visible = pytest.mark.skipif(not VISIBLE, reason="set OPEN27_HARDWARE_VISIBLE=1 for visible previews")


def run(coro_fn):
    """Run ``coro_fn(client)`` with a client for the paired device."""
    store = CredentialStore()
    wanted = os.environ.get("OPEN27_DEVICE_ID")
    paired = [c for c in store.list() if not wanted or c.device_id == wanted]
    if not paired:
        pytest.skip("No paired device; run examples/hardware_check.py first")

    async def main():
        async with DeviceClient.from_credentials(paired[-1]) as client:
            return await coro_fn(client)

    return asyncio.run(main())


def tone(seconds: float = 0.4, hz: int = 660, volume: float = 0.15) -> bytes:
    rate = 16000
    frames = b"".join(struct.pack("<h", int(volume * 32767 * math.sin(2 * math.pi * hz * i / rate)))
                      for i in range(int(seconds * rate)))
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(frames)
    return buffer.getvalue()


# ----- read-only ---------------------------------------------------------------

@needs_device
def test_ping_and_signed_read():
    async def check(client):
        await client.ping()
        system = (await client.get("/data/user/system")).data
        assert isinstance(system.get("capabilities"), dict)
    run(check)


@needs_device
def test_events_send_initial_state():
    async def check(client):
        stream = EventStream(client, ["character_model"], max_reconnects=0)

        async def first_state():
            async for event in stream:
                if event.topic == "character_model":
                    return event.data
        try:
            data = await asyncio.wait_for(first_state(), 10)
        finally:
            await stream.close()
        assert data.get("load_generation")
    run(check)


@needs_device
def test_body_reads():
    async def check(client):
        body = Body(client)
        assert await body.characters()
        assert (await body.current_slot()).get("slot_number")
        assert "level" in await body.brightness()
        assert "enabled" in await body.light_switch()
        library = await body.animation_library()
        assert library.get("entries") and library.get("snapshot", {}).get("load_generation")
        assert (await body.expression_bindings()).get("snapshot", {}).get("channels") is not None
        assert "enabled" in await ProactiveControl(client).read()
        assert "formats" in await Media(client).capabilities()
    run(check)


@needs_device
def test_capability_report():
    async def check(client):
        report = await capability_report(client)
        print("\n" + "\n".join(f"  {c['status']:<20} {c['id']}" for c in report["capabilities"]))
        assert report["capabilities"]
    run(check)


# ----- reversible writes ------------------------------------------------------

@needs_writes
def test_signed_json_write_round_trip():
    """Confirms the 'json' payload mode by writing brightness back to its current value."""
    async def check(client):
        body = Body(client)
        current = await body.brightness()
        if not current.get("writable") or current.get("level") is None:
            pytest.skip("Brightness isn't writable on this device")
        assert (await body.set_brightness(current["level"]))["level"] == current["level"]
    run(check)


@needs_writes
def test_proactive_suspend_and_restore(tmp_path):
    async def check(client):
        control = ProactiveControl(client, backup_dir=tmp_path)
        before = await control.read()
        try:
            await control.suspend()
            assert (await control.read())["enabled"] is False
        finally:
            await control.restore()
        assert await control.read() == before
    run(check)


# ----- audible / visible (observe the device while these run) -----------------

@needs_audible
def test_playback_reaches_a_final_state():
    async def check(client):
        result = await Media(client).play(tone(), volume=0.3, timeout=15)
        print(f"\n  playback: {result.state} session={result.session_id}")
        assert result.state == "completed", result
    run(check)


@needs_audible
def test_voice_round_trip():
    """Records 3 s from the device mic (say something), then plays it back through the device."""
    from open27.voice import Recorder

    async def check(client):
        print("\n  recording 3 s from the device microphone...")
        capture = await Recorder(client).record(3)
        assert capture.audio[:4] == b"RIFF", capture.audio_format
        print(f"  captured {len(capture.audio)} bytes ({capture.audio_format}, {capture.duration_ms} ms); playing it back")
        result = await Media(client).play(capture.audio, "audio/wav", timeout=20)
        print(f"  playback: {result.state}")
        assert result.state == "completed", result
    run(check)


def pause(prompt: str) -> None:
    """Wait for Enter (when run interactively with -s) so the viewer knows when to look."""
    try:
        input(f"\n  {prompt} Press Enter, then watch the device... ")
    except (EOFError, OSError):
        pass


@needs_visible
def test_visible_previews():
    async def check(client):
        body = Body(client)
        pause("Next: animation preview.")
        talk = sorted(await body.find_animations(context="talk"), key=lambda e: e.get("duration_seconds") or 999)
        if talk:
            pick = talk[0]
            print(f"\n  previewing animation {pick['animation_id']} ({pick.get('duration_seconds')} s)...")
            started = asyncio.get_running_loop().time()
            await body.preview_animation(pick["animation_id"])
            took = asyncio.get_running_loop().time() - started
            print(f"  preview call returned after {took:.1f} s: did the character animate?")
        model = await body.model()
        if model.get("morphs"):
            ref = model["morphs"][0]["ref"]
            pause(f"Next: morph '{ref.get('morph_name')}' set to full for 5 s, then reset.")
            await body.preview_morph(ref, 1.0, model=model)
            await asyncio.sleep(5)
            await body.reset_morph(ref)
            print(f"  previewed morph {ref.get('morph_name')}: did it change and then reset?")
        channels = (await body.expression_bindings()).get("snapshot", {}).get("channels") or []
        supported = [c["key"] for c in channels if c.get("supported")]
        if supported:
            pause(f"Next: expression '{supported[0]}' held for 5 s.")
            await body.test_expression(supported[0], seconds=5)
            print(f"  tested expression {supported[0]}: did it show?")
        else:
            print("  no expression channel has bound morph targets on this model")
    run(check)
