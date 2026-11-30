# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
#
# Copyright (c) 2026 Square Beret

"""Quick, safe checks used by the setup page (Check step, Feature Test) and ``open27 test``.

Each check leaves the device as it found it, except ``character`` (a one-way switch: run it again to switch back).
``SILENT_CHECKS`` only read. ``AUTO_CHECKS`` verify themselves, so no one needs to say whether they worked.
Some checks take parameters (a slot, an outfit, an animation, a channel...); ``check_options`` lists the choices.
"""

from __future__ import annotations

import asyncio
import io
import math
import struct
import uuid
import wave
import zlib
from typing import Any, Awaitable, Callable

from .host.api import CommandResult, Device
from .transport import errors

Params = dict[str, Any]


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


def test_card(width: int = 480, height: int = 480) -> bytes:
    """An Open27 test card as a PNG: green and dark diagonal bands with a light frame, unmistakable on screen."""
    rows = []
    for y in range(height):
        row = bytearray(b"\x00")  # filter type 0
        for x in range(width):
            if x < 12 or y < 12 or x >= width - 12 or y >= height - 12:
                row += b"\xee\xf5\xf0"
            elif ((x + y) // 40) % 2:
                row += b"\x23\xd1\x8b"
            else:
                row += b"\x10\x16\x13"
        rows.append(bytes(row))

    def chunk(kind: bytes, body: bytes) -> bytes:
        return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body) & 0xFFFFFFFF)

    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(b"".join(rows), 9)) + chunk(b"IEND", b"")


def _failed(cid: str, exc: errors.Open27Error, data: Any = None) -> CommandResult:
    return CommandResult(cid, "failed", data, exc.to_dict())


# ----- voice -----------------------------------------------------------------
async def _tone(device: Device, cid: str, p: Params) -> CommandResult:
    result = await device.media.play(tone(), volume=0.4, timeout=15, correlation_id=cid)
    return CommandResult(cid, result.state, {"session_id": result.session_id}, result.error)


async def _roundtrip(device: Device, cid: str, p: Params) -> CommandResult:
    capture = await device.recorder.record(3, correlation_id=cid)
    result = await device.media.play(capture.audio, "audio/wav", timeout=20, correlation_id=cid)
    return CommandResult(cid, result.state, {"captured_ms": capture.duration_ms}, result.error)


# ----- system ----------------------------------------------------------------
async def _proactive(device: Device, cid: str, p: Params) -> CommandResult:
    """Automatic: suspend CODIE's own conversation, check it reads back off, restore, check it's identical."""
    if device.proactive.suspended():
        return _failed(cid, errors.Conflict("Open27 is already holding CODIE's own conversation off (your app orchestrates)"))
    before = await device.proactive.read()
    await device.proactive.suspend(correlation_id=cid)
    try:
        during = await device.proactive.read()
    finally:
        await device.proactive.restore(correlation_id=cid)
    after = await device.proactive.read()
    if during.get("enabled") is not False:
        return _failed(cid, errors.Unsupported("CODIE accepted the change but its conversation didn't read back as off"))
    if after != before:
        return _failed(cid, errors.Conflict("CODIE's conversation settings didn't come back exactly as they were"))
    return CommandResult(cid, "completed", {"note": "Suspended, then restored exactly"})


# ----- screen ----------------------------------------------------------------
async def _screen(device: Device, cid: str, p: Params) -> CommandResult:
    """Screen off for 2 s, then back on (only if it was on)."""
    state = await device.body.screen()
    if state.get("on") is False:
        return _failed(cid, errors.Conflict("The screen is off; turn it on first"))
    await device.body.set_screen(False, correlation_id=cid)
    try:
        await asyncio.sleep(2)
    finally:
        await device.body.set_screen(True, correlation_id=cid)
    return CommandResult(cid, "completed", {"note": "Screen off for 2 s, then back on"})


async def _dim(device: Device, cid: str, p: Params) -> CommandResult:
    """Brightness down (or up, if already low) for 2 s, then back."""
    state = await device.body.brightness()
    level = state.get("level")
    if level is None:
        return _failed(cid, errors.Unsupported("CODIE didn't report a brightness level"))
    target = 10 if level > 40 else 90
    await device.body.set_brightness(target, correlation_id=cid)
    try:
        await asyncio.sleep(2)
    finally:
        await device.body.set_brightness(int(level), correlation_id=cid)
    return CommandResult(cid, "completed", {"note": f"Brightness {level} to {target} for 2 s, then back"})


async def _image(device: Device, cid: str, p: Params) -> CommandResult:
    """Show the Open27 test card for 5 s."""
    result = await device.media.show_image(test_card(), "image/png", seconds=5, correlation_id=cid)
    if result.state in ("failed", "cancelled"):
        return CommandResult(cid, result.state, None, result.error)
    return CommandResult(cid, "completed", {"note": "Test card shown for 5 s"})


# ----- character -------------------------------------------------------------
async def _character(device: Device, cid: str, p: Params) -> CommandResult:
    """One-way: switch to the chosen slot (default: the next one). Run again to switch back."""
    current = (await device.body.current_slot()).get("slot_number")
    chars = {c.get("slot_number"): c for c in await device.body.characters()}
    slot = int(p.get("slot") or 0) or next((s for s in sorted(chars) if s != current), None)
    if slot is None or slot not in chars:
        return _failed(cid, errors.InvalidRequest("Choose a character slot that has a character"))
    model = await device.body.switch_slot(slot, correlation_id=cid)
    return CommandResult(cid, "completed", {"slot": slot, "name": chars[slot].get("name"), "from_slot": current,
                                            "model": model.get("name")})


def _cloths(character: dict[str, Any]) -> list[int]:
    return [int(c) for c in str(character.get("available_cloths") or "").split(",") if c.strip().isdigit()]


async def _outfit(device: Device, cid: str, p: Params) -> CommandResult:
    """Apply the chosen outfit (default: another one) for 4 s, then put the original back."""
    slot = await device.body.current_slot()
    original = slot.get("selected_cloth")
    character = next((c for c in await device.body.characters() if c.get("slot_number") == slot.get("slot_number")), {})
    cloths = _cloths(character)
    choice = int(p.get("cloth") or 0) or next((c for c in cloths if c != original), None)
    if choice is None or choice not in cloths:
        return _failed(cid, errors.Unsupported("This character has only one outfit"))
    await device.body.apply_outfit(choice, correlation_id=cid)
    try:
        await device.body.wait_for_model(correlation_id=cid)
        await asyncio.sleep(4)
    finally:
        if original is not None and original != choice:
            await device.body.apply_outfit(int(original), correlation_id=cid)
    return CommandResult(cid, "completed", {"note": f"Outfit {choice} for 4 s, then outfit {original} again"})


# ----- lights ----------------------------------------------------------------
_SWITCHES = ("enabled", "normalEnabled", "musicEnabled")


async def _lights(device: Device, cid: str, p: Params) -> CommandResult:
    """Blink: every light switch off (main, normal and music) for 3 s, then back exactly as they were.

    ``normalEnabled`` overrides ``enabled`` on the device, so all three are switched. Completed only when the
    device reads back as changed.
    """
    original = await device.body.light_switch()
    target = not any(original.get(k) is not False for k in _SWITCHES)  # if everything is already off, blink on
    await device.body.set_light_switch(enabled=target, normal=target, music=target, correlation_id=cid)
    try:
        after = await device.body.light_switch()
        changed = all(after.get(k) is target for k in _SWITCHES)
        await asyncio.sleep(3)
    finally:
        await device.body.set_light_switch(enabled=original.get("enabled", True), normal=original.get("normalEnabled", True),
                                           music=original.get("musicEnabled", True), correlation_id=cid)
    if not changed:
        return _failed(cid, errors.Unsupported("CODIE accepted the change but its light switch didn't read back as changed"),
                       {"read_back": after})
    return CommandResult(cid, "completed", {"note": f"Lights switched {'on' if target else 'off'} for 3 s, then restored"})


def light_draft(layer: dict[str, Any] | None = None, *, seconds: int = 5) -> dict[str, Any]:
    """An unsaved light project for preview: one segment, one layer lighting all 17 LEDs."""
    ms = seconds * 1000
    green = {"r": 35, "g": 209, "b": 139}
    default_layer = {"layerId": "open27-test", "kind": "solid", "type": "solid", "enabled": True, "brightness": 100,
                     "ledRange": {"start": 0, "endInclusive": 16}, "primaryColor": green, "secondaryColor": green,
                     "speed": 50, "fps": 1, "contentDurationMs": ms, "keyframes": [0], "frames": [{"colors": [green] * 17}]}
    return {"name": "Open27 test pattern", "version": 2, "mode": "normal", "ledCount": 17, "durationMs": ms,
            "segments": [{"segmentId": "open27-test", "startMs": 0, "durationMs": ms,
                          "layers": [layer if layer is not None else default_layer]}]}


async def _light_pattern(device: Device, cid: str, p: Params) -> CommandResult:
    """Preview a light project for 5 s, then stop: a saved one (``project``) or Open27's test pattern."""
    project = p.get("project") or ""
    client = device.body.client
    if project and project != "open27":
        await device.body.preview_light(project, correlation_id=cid)
    else:
        await client.post("/data/user/light-projects/preview", json={"project": light_draft(p.get("draft_layer"))},
                          correlation_id=cid)
    try:
        await asyncio.sleep(5)
    finally:
        await device.body.stop_light_preview(correlation_id=cid)
    return CommandResult(cid, "completed", {"note": "Light pattern previewed for 5 s, then stopped"})


# ----- animation -------------------------------------------------------------
# Contexts that stand out from the character's idle movement, best first.
DISTINCTIVE = ("dance_groove", "spin", "wave", "greet", "happy", "excited", "talk")


async def _animate(device: Device, cid: str, p: Params) -> CommandResult:
    """Play the chosen animation, or the shortest distinctive one."""
    library = (await device.body.animation_library()).get("entries") or []
    if p.get("animation_id"):
        pick = next((e for e in library if str(e.get("animation_id")) == str(p["animation_id"])), None)
        if pick is None:
            return _failed(cid, errors.InvalidRequest("That animation isn't in this character's library"))
        context = p.get("context") or ""
    else:
        pick, context = None, ""
        for context in DISTINCTIVE:
            matches = [e for e in library if context in (e.get("contexts") or []) and (e.get("duration_seconds") or 0) <= 12]
            if matches:
                pick = sorted(matches, key=lambda e: e.get("duration_seconds") or 999)[0]
                break
        if pick is None:
            return _failed(cid, errors.Unsupported("No suitable animation in this model's library"))
    await device.body.preview_animation(pick["animation_id"], correlation_id=cid)
    return CommandResult(cid, "completed", {"animation_id": pick["animation_id"], "name": pick.get("name"),
                                            "context": context, "seconds": pick.get("duration_seconds")})


async def _preference(device: Device, cid: str, p: Params) -> CommandResult:
    """Automatic: tag one animation, check the tag reads back, then put its tags back."""
    entries = (await device.body.animation_library()).get("entries") or []
    if not entries:
        return _failed(cid, errors.Unsupported("CODIE's animation library is empty"))
    entry = entries[0]
    aid = str(entry["animation_id"])
    original = list((entry.get("preference") or {}).get("user_tags") or [])
    await device.body.set_animation_preference(aid, user_tags=original + ["open27-test"], correlation_id=cid)
    try:
        now = next((e for e in (await device.body.animation_library()).get("entries") or [] if str(e.get("animation_id")) == aid), {})
        tagged = "open27-test" in ((now.get("preference") or {}).get("user_tags") or [])
    finally:
        await device.body.set_animation_preference(aid, user_tags=original, correlation_id=cid)
    if not tagged:
        return _failed(cid, errors.Unsupported("CODIE accepted the preference but it didn't read back"))
    return CommandResult(cid, "completed", {"note": "Preference set, read back and restored"})


# ----- face ------------------------------------------------------------------
async def _morph(device: Device, cid: str, p: Params) -> CommandResult:
    """Set the chosen blend shape fully on for 2 s, then reset it."""
    model = await device.body.model()
    morphs = model.get("morphs") or []
    if not morphs:
        return _failed(cid, errors.Unsupported("This character has no blend shapes"))
    index = int(p.get("morph") or 0)
    if not 0 <= index < len(morphs):
        return _failed(cid, errors.InvalidRequest("Choose a blend shape from the list"))
    ref = morphs[index].get("ref") or morphs[index]
    await device.body.preview_morph(ref, 1.0, model=model, correlation_id=cid)
    try:
        await asyncio.sleep(2)
    finally:
        await device.body.reset_morph(ref, model=model, correlation_id=cid)
    return CommandResult(cid, "completed", {"morph": ref.get("morph_name") or morphs[index].get("name") or index})


async def _expression(device: Device, cid: str, p: Params) -> CommandResult:
    """Hold the chosen expression channel (default: the first bound one) for 3 s."""
    channels = ((await device.body.expression_bindings()).get("snapshot") or {}).get("channels") or []
    supported = [c["key"] for c in channels if c.get("supported")]
    if not supported:
        return _failed(cid, errors.Unsupported("This character has no expression channels with bound morph targets"))
    key = p.get("channel") or supported[0]
    if key not in supported:
        return _failed(cid, errors.InvalidRequest(f"Expression channel {key!r} isn't bound on this character"))
    await device.body.test_expression(key, 3, correlation_id=cid)
    return CommandResult(cid, "completed", {"channel": key})


# ----- read-only, for the automatic Check step ------------------------------------
async def _brightness(device: Device, cid: str, p: Params) -> CommandResult:
    """Read-only: the screen brightness reads back."""
    state = await device.body.brightness()
    if "level" not in state:
        return _failed(cid, errors.Unsupported("CODIE didn't report a brightness level"))
    return CommandResult(cid, "completed", {"level": state.get("level"), "writable": state.get("writable")})


async def _library(device: Device, cid: str, p: Params) -> CommandResult:
    """Read-only: the animation library reads back with entries."""
    entries = (await device.body.animation_library()).get("entries") or []
    if not entries:
        return _failed(cid, errors.Unsupported("CODIE's animation library came back empty"))
    return CommandResult(cid, "completed", {"entries": len(entries)})


CHECKS: dict[str, Callable[[Device, str, Params], Awaitable[CommandResult]]] = {
    "tone": _tone,
    "roundtrip": _roundtrip,
    "proactive": _proactive,
    "screen": _screen,
    "dim": _dim,
    "image": _image,
    "character": _character,
    "outfit": _outfit,
    "lights": _lights,
    "light_pattern": _light_pattern,
    "animate": _animate,
    "preference": _preference,
    "morph": _morph,
    "expression": _expression,
    "brightness": _brightness,
    "library": _library,
}

# Checks that make no sound, move nothing and record nothing: the setup page's automatic Check step runs them.
SILENT_CHECKS = ("brightness", "library")
# Checks that verify themselves: their result is recorded as the user's answer.
AUTO_CHECKS = ("proactive", "preference")

# Which capabilities a successful check (plus the user's "yes, it worked") confirms.
CHECK_CAPABILITIES: dict[str, list[str]] = {
    "tone": ["voice.playback"],
    "roundtrip": ["voice.capture", "voice.playback"],
    "proactive": ["system.proactive_control"],
    "screen": ["screen.power"],
    "dim": ["screen.brightness"],
    "image": ["screen.image"],
    "character": ["character.switch"],
    "outfit": ["character.outfit"],
    "lights": ["lights.switch"],
    "light_pattern": ["lights.projects"],
    "animate": ["animation.find", "animation.preview"],
    "preference": ["animation.preferences"],
    "morph": ["morph.preview"],
    "expression": ["expression.test"],
    "brightness": [],
    "library": [],
}


async def check_options(device: Device, name: str, params: Params | None = None) -> dict[str, Any]:
    """The choices a check offers (``{"options": [{"value", "label"}], "default"}``), plus ``applies: False`` and a
    ``reason`` when the check can't run on the current character. ``animate`` lists contexts, or with
    ``params["context"]`` the animations in that context."""
    p = params or {}
    if name == "character":
        current = (await device.body.current_slot()).get("slot_number")
        chars = sorted(await device.body.characters(), key=lambda c: c.get("slot_number") or 0)
        return {"options": [{"value": c["slot_number"], "label": f"{c['slot_number']}: {c.get('name') or 'Character'}"
                             + (" (now)" if c["slot_number"] == current else "")} for c in chars],
                "default": next((c["slot_number"] for c in chars if c["slot_number"] != current), current)}
    if name == "outfit":
        slot = await device.body.current_slot()
        chars = await device.body.characters()
        names = {c.get("slot_number"): c.get("name") or f"Character {c.get('slot_number')}" for c in chars}
        character = next((c for c in chars if c.get("slot_number") == slot.get("slot_number")), {})
        cloths = _cloths(character)
        if len(cloths) < 2:
            return {"options": [], "applies": False, "reason": "This character has only one outfit"}
        current = slot.get("selected_cloth")
        # A custom character's outfit slot can point at another character's original outfit ("slot:cloth" per
        # outfit, comma-separated); then picking it loads that character's model.
        links = str(character.get("link_other_original_cloth") or "").split(",")

        def label(c: int) -> str:
            link = links[c - 1].strip() if 0 < c <= len(links) else ""
            text = f"Outfit {c}"
            if ":" in link:
                other, cloth = link.split(":", 1)
                if other.isdigit():
                    text += f" ({names.get(int(other), 'character ' + other)}'s outfit {cloth})"
            return text + (" (now)" if c == current else "")
        return {"options": [{"value": c, "label": label(c)} for c in cloths],
                "default": next((c for c in cloths if c != current), cloths[0])}
    if name == "light_pattern":
        saved = await device.body.light_projects()
        return {"options": [{"value": "open27", "label": "Open27 test pattern"}] +
                [{"value": s["id"], "label": s.get("name") or s["id"]} for s in saved if s.get("id")], "default": "open27"}
    if name == "animate":
        entries = (await device.body.animation_library()).get("entries") or []
        if p.get("context"):
            found = sorted((e for e in entries if p["context"] in (e.get("contexts") or [])),
                           key=lambda e: e.get("duration_seconds") or 999)[:60]
            return {"options": [{"value": str(e["animation_id"]), "label": f"{e.get('name') or e['animation_id']} · "
                                 f"{round(e.get('duration_seconds') or 0, 1)} s"} for e in found],
                    "default": str(found[0]["animation_id"]) if found else None}
        counts: dict[str, int] = {}
        for e in entries:
            for c in e.get("contexts") or []:
                counts[c] = counts.get(c, 0) + 1
        ordered = sorted(counts, key=lambda c: (c not in DISTINCTIVE, -counts[c]))
        return {"options": [{"value": c, "label": f"{c.replace('_', ' ')} ({counts[c]})"} for c in ordered],
                "default": ordered[0] if ordered else None}
    if name == "morph":
        morphs = (await device.body.model()).get("morphs") or []
        if not morphs:
            return {"options": [], "applies": False, "reason": "This character has no blend shapes"}
        def label(i: int, m: dict[str, Any]) -> str:
            ref = m.get("ref") if isinstance(m.get("ref"), dict) else m
            return str(ref.get("morph_name") or m.get("name") or f"Blend shape {i + 1}")
        return {"options": [{"value": i, "label": label(i, m)} for i, m in enumerate(morphs)], "default": 0}
    if name == "expression":
        channels = ((await device.body.expression_bindings()).get("snapshot") or {}).get("channels") or []
        supported = [c["key"] for c in channels if c.get("supported")]
        if not supported:
            return {"options": [], "applies": False, "reason": "This character has no expression channels with bound morph targets"}
        return {"options": [{"value": k, "label": k} for k in supported], "default": supported[0]}
    return {"options": []}


async def run_check(device: Device, name: str, params: Params | None = None, *, correlation_id: str | None = None) -> CommandResult:
    cid = correlation_id or uuid.uuid4().hex
    check = CHECKS.get(name)
    if check is None:
        return _failed(cid, errors.InvalidRequest(f"Unknown check {name!r}"))
    try:
        return await check(device, cid, dict(params or {}))
    except errors.Open27Error as exc:
        return _failed(cid, exc)


def summary(result: CommandResult) -> dict[str, Any]:
    return result.to_dict()
