# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
#
# Copyright (c) 2026 Square Beret

"""Capability report: what Open27 can do with this device, and how sure we are.

Each capability has one status:

* ``verified``: checked on real hardware (recorded in ``data/verification.json``);
* ``documented_untested``: in the specification but not yet checked;
* ``unsupported``: not possible (no endpoint, or the device's own feature flag is off).

The device's ``/data/user/system`` ``capabilities`` map holds feature flags
(e.g. ``lab.custom_animations``). Where a capability depends on one, a
``false`` flag makes it unsupported.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from importlib import resources
from typing import Any

from .transport.client import DeviceClient


@dataclass(frozen=True)
class Capability:
    id: str
    category: str  # agent | voice | expression | movement | screen | system
    description: str
    device_flag: str | None = None
    default: str = "documented_untested"
    notes: str = ""


CATALOG: tuple[Capability, ...] = (
    Capability("agent.message", "agent", "Exchange one silent text turn with CODIE's own agent", notes="default: no interruption, tools, or retained history; requires CODIE orchestration in the host app"),
    Capability("agent.speech", "agent", "CODIE speaks its reply to an agent message aloud (speech=device)"),
    Capability("agent.memory", "agent", "Keep an agent message in CODIE's chat history or memory (retention=chat/full)",
               notes="CODIE is single-user: kept messages count as the owner's own words"),
    Capability("agent.tools", "agent", "Let CODIE use its tools while answering an agent message (tools=all)",
               notes="an outside app's message can then trigger device and external tool actions"),
    Capability("agent.cancel", "agent", "Check or cancel a running agent turn"),
    Capability("conversation.state", "system", "Read whether CODIE is idle, listening, thinking or talking"),
    Capability("voice.say", "voice", "Speak exact text in CODIE's voice, without a model or chat history"),
    Capability("voice.capture", "voice", "Push-to-talk recording from the device microphone (30 s cap)"),
    Capability("voice.playback", "voice", "Play host audio through a media session, with final status"),
    Capability("system.proactive_control", "system", "Suspend and restore the device's own proactive conversation"),
    Capability("screen.image", "screen", "Show an image or video on the screen", notes="may be unavailable while the main UI is visible"),
    Capability("screen.power", "screen", "Turn the screen on or off"),
    Capability("screen.brightness", "screen", "Read and set screen brightness"),
    Capability("character.switch", "expression", "Switch character slot and wait for the model to load"),
    Capability("character.outfit", "expression", "Apply an outfit"),
    Capability("lights.switch", "expression", "Light master switch"),
    Capability("lights.projects", "expression", "Apply or preview light projects"),
    Capability("animation.find", "expression", "Search the animation library by context tag"),
    Capability("animation.preview", "expression", "Play one animation now (editor preview)", notes="editor-style call"),
    Capability("animation.preferences", "expression", "Steer which animations the device picks"),
    Capability("animation.custom", "expression", "Custom (USER) animations", device_flag="lab.custom_animations"),
    Capability("morph.preview", "expression", "Set a blend shape live without saving", notes="editor-style call"),
    Capability("expression.test", "expression", "Hold an expression channel on (editor test mode)", notes="editor-style call; needs bound morph targets"),
    Capability("movement.rotate", "movement", "Rotate the base", default="unsupported", notes="no documented endpoint"),
    Capability("movement.face_tracking", "movement", "Turn toward the user", default="unsupported",
               notes="runs on the device; not controllable or observable through the API"),
)


def load_verification() -> dict[str, Any]:
    """The packaged verification table."""
    text = resources.files("open27").joinpath("data/verification.json").read_text(encoding="utf-8")
    return json.loads(text)


async def capability_report(client: DeviceClient, *, verification: dict[str, Any] | None = None,
                            confirmations: dict[str, dict[str, Any]] | None = None) -> dict[str, Any]:
    """Build the capability report for the connected device (see HOST_CONTRACT.md).

    ``confirmations`` are the user's own "did it work?" answers for this device: a
    yes makes a capability ``verified`` with the note "Confirmed on this device".
    """
    system = (await client.get("/data/user/system")).data or {}
    flags: dict[str, bool] = system.get("capabilities") or {}
    table = verification if verification is not None else load_verification()
    features: dict[str, Any] = table.get("features", {})
    report = []
    for cap in CATALOG:
        entry = features.get(cap.id, {})
        status = entry.get("status", cap.default)
        device_supported = cap.default != "unsupported"
        if cap.device_flag is not None:
            device_supported = bool(flags.get(cap.device_flag, False))
        if not device_supported:
            status = "unsupported"
        notes = "; ".join(n for n in (cap.notes, entry.get("notes", "")) if n)
        local = (confirmations or {}).get(cap.id)
        item = {"id": cap.id, "category": cap.category, "description": cap.description,
                "status": status, "device_supported": device_supported, "notes": notes}
        if local is not None and device_supported:
            item["confirmed_here"] = bool(local.get("works"))
            if local.get("works"):
                item["status"] = "verified"
                item["notes"] = "Confirmed on this device" + (f"; {notes}" if notes else "")
            else:
                item["notes"] = "Didn't work when tried on this device" + (f"; {notes}" if notes else "")
        report.append(item)
    creds = client.credentials
    return {
        "device_id": creds.device_id if creds else "",
        "firmware": creds.version if creds else "",
        "api_version": table.get("api_version", ""),
        "capabilities": report,
    }
