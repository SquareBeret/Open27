# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
#
# Copyright (c) 2026 Square Beret

"""Python host API (Documentation/HOST_CONTRACT.md).

    device = await Device.open()                      # the paired device (or pass device_id)
    result = await device.command("voice.play", {"audio_base64": ..., "content_type": "audio/wav"})
    async for event in device.events(["chat_turn"]):  # device and Open27 events
        ...
    report = await device.capabilities()
    await device.close()

Every command returns a :class:`CommandResult` with a contract state
(``accepted``, ``completed``, ``cancelled``, ``failed``, ``unknown``) and never
raises for device errors: those come back as ``failed`` with a typed error.
The local service (``open27 serve``) calls exactly this API.
"""

from __future__ import annotations

import base64
import asyncio
import uuid
from urllib.parse import quote
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Iterable

import httpx

from ..body import Body
from ..capabilities import capability_report
from ..credentials import CredentialStore, DeviceCredentials
from ..proactive import ProactiveControl
from ..provider import ProviderSetup
from ..transport import errors
from ..transport.client import DeviceClient
from ..transport.events import EventStream
from ..voice import Media, PlaybackResult, Recorder, _final_state

DEFAULT_TOPICS = ("chat_turn", "chat_history", "character_model")


@dataclass
class CommandResult:
    correlation_id: str
    state: str
    data: Any = None
    error: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {"correlation_id": self.correlation_id, "state": self.state, "data": self.data, "error": self.error}


def _b64(params: dict[str, Any], key: str) -> bytes:
    value = params.get(key)
    if not isinstance(value, str) or not value:
        raise errors.InvalidRequest(f"'{key}' (base64) is required")
    try:
        return base64.b64decode(value, validate=True)
    except ValueError as exc:
        raise errors.InvalidRequest(f"'{key}' is not valid base64") from exc


def _playback(result: PlaybackResult) -> tuple[str, Any, dict[str, Any] | None]:
    return result.state, {"session_id": result.session_id, "session": result.session}, result.error


class Device:
    """One paired device, ready for commands, events and capability reports."""

    def __init__(
        self,
        credentials: DeviceCredentials,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        events_connect: Callable[[str], Awaitable[Any]] | None = None,
        proactive_backup_dir: str | None = None,
    ) -> None:
        self.credentials = credentials
        self.client = DeviceClient.from_credentials(credentials, transport=transport)
        self.recorder = Recorder(self.client)
        self.media = Media(self.client)
        self.body = Body(self.client)
        self.proactive = ProactiveControl(self.client, backup_dir=proactive_backup_dir)
        self.provider = ProviderSetup(self.client, backup_dir=proactive_backup_dir)
        self._events_connect = events_connect

    @property
    def device_id(self) -> str:
        return self.credentials.device_id

    @classmethod
    async def open(cls, device_id: str | None = None, *, store: CredentialStore | None = None, **kwargs: Any) -> "Device":
        """Open a paired device from the credential store (the only one if ``device_id`` is omitted)."""
        paired = (store or CredentialStore()).list()
        if device_id:
            paired = [c for c in paired if c.device_id == device_id]
        if not paired:
            raise errors.Unauthorized("No paired device" + (f" with id {device_id}" if device_id else "") + "; pair first")
        if len(paired) > 1 and not device_id:
            raise errors.InvalidRequest("Several devices are paired; pass device_id")
        return cls(paired[0], **kwargs)

    async def close(self) -> None:
        await self.client.aclose()

    async def __aenter__(self) -> "Device":
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self.close()

    # ----- sense ---------------------------------------------------------
    async def capabilities(self, confirmations: dict[str, dict[str, Any]] | None = None) -> dict[str, Any]:
        """Capability report; ``confirmations`` are the user's own "did it work?" answers."""
        return await capability_report(self.client, confirmations=confirmations)

    def events(self, topics: Iterable[str] = DEFAULT_TOPICS, **kwargs: Any) -> EventStream:
        """An event stream (async iterator). Pass ``on_recover`` to resync state after a reconnect."""
        if self._events_connect is not None:
            kwargs.setdefault("connect", self._events_connect)
        return EventStream(self.client, topics, **kwargs)

    async def online(self) -> bool:
        try:
            await self.client.ping()
            return True
        except errors.Open27Error:
            return False

    # ----- act -----------------------------------------------------------
    async def command(self, name: str, params: dict[str, Any] | None = None, *,
                      correlation_id: str | None = None) -> CommandResult:
        """Run one contract command. Device errors become a ``failed`` result, never an exception."""
        correlation_id = (correlation_id or uuid.uuid4().hex)[:128]
        handler = COMMANDS.get(name)
        if handler is None:
            error = errors.InvalidRequest(f"Unknown command {name!r}")
            return CommandResult(correlation_id, "failed", None, error.to_dict())
        try:
            state, data, error = await handler(self, dict(params or {}), correlation_id)
            return CommandResult(correlation_id, state, data, error)
        except errors.Open27Error as exc:
            return CommandResult(correlation_id, "failed", None, exc.to_dict())


Handler = Callable[[Device, dict[str, Any], str], Awaitable[tuple[str, Any, dict[str, Any] | None]]]


async def _voice_capture(d: Device, p: dict[str, Any], cid: str):
    capture = await d.recorder.record(float(p.get("seconds", 5)), correlation_id=cid)
    return "completed", {"audio_base64": base64.b64encode(capture.audio).decode(), "audio_format": capture.audio_format,
                         "duration_ms": capture.duration_ms}, None


_TERMINAL = {"completed", "failed", "cancelled"}
_TURNS = "/data/user/chat/turns/"
_UTTERANCES = "/data/user/tts/utterances/"
# agent.message options: the first value of each is the default (silent, nothing kept, no tools).
AGENT_OPTIONS = {"retention": ("none", "chat", "full"), "speech": ("none", "device"), "tools": ("none", "all")}


def _unknown(data: Any, message: str, kind: str = "device") -> tuple[str, Any, dict[str, Any]]:
    return "unknown", data, {"kind": kind, "message": message, "retryable": False}


def _text(p: dict[str, Any], limit: int) -> str:
    text = p.get("text")
    if not isinstance(text, str) or not text.strip() or len(text) > limit:
        raise errors.InvalidRequest(f"'text' must contain 1-{limit} characters")
    return text


def _task_id(p: dict[str, Any], key: str) -> str:
    value = p.get(key)
    if not isinstance(value, str) or not value or len(value) > 256:
        raise errors.InvalidRequest(f"'{key}' is required")
    return value


def _timeout(p: dict[str, Any], default: float) -> float:
    value = p.get("timeout", default)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 5 <= value <= 180:
        raise errors.InvalidRequest("'timeout' must be 5-180 seconds")
    return float(value)


async def _current_slot(d: Device) -> int:
    slot = (await d.body.current_slot()).get("slot_number")
    if type(slot) is not int or not 1 <= slot <= 5:
        raise errors.InvalidRequest("Current character slot is unavailable")
    return slot


def _native_request_id(d: Device, command: str, cid: str) -> str:
    """Host correlation IDs need not be UUIDs; derive a stable native request ID (same call, same ID)."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"{d.device_id}:{command}:{cid}"))


def _turn_data(turn_id: str, request_id: str | None, snapshot: dict[str, Any]) -> dict[str, Any]:
    data = {"turn_id": turn_id, "request_id": request_id or snapshot.get("request_id"),
            "text": str(snapshot.get("assistant_text") or "")[:16000]}
    if snapshot.get("state") not in _TERMINAL and snapshot.get("state"):
        data["native_state"] = snapshot["state"]
    return data


def _utterance_data(utterance_id: str, snapshot: dict[str, Any]) -> dict[str, Any]:
    return {"utterance_id": utterance_id, "request_id": snapshot.get("request_id"), "native_state": snapshot.get("state")}


async def _follow(read: Callable[[], Awaitable[dict[str, Any]]], snapshot: dict[str, Any], seconds: float
                  ) -> tuple[dict[str, Any], bool | None]:
    """Poll a native task until it is terminal. Returns (last snapshot, finished); finished is None if status was lost."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + seconds
    while snapshot.get("state") not in _TERMINAL:
        if loop.time() >= deadline:
            return snapshot, False
        await asyncio.sleep(0.25)
        try:
            snapshot = await read()
        except errors.Open27Error:
            return snapshot, None
    return snapshot, True


async def _agent_message(d: Device, p: dict[str, Any], cid: str):
    """One native CODIE text turn. Defaults: silent, no interruption, no tools, nothing kept."""
    text = _text(p, 4000)
    options = {}
    for key, allowed in AGENT_OPTIONS.items():
        value = p.get(key, allowed[0])
        if value not in allowed:
            raise errors.InvalidRequest(f"'{key}' must be one of: {', '.join(allowed)}")
        options[key] = value
    timeout = _timeout(p, 90 if options["speech"] == "device" else 35)
    slot = await _current_slot(d)
    request_id = _native_request_id(d, "agent.message", cid)
    try:
        snapshot = (await d.client.post("/data/user/chat/turns", json={
            "request_id": request_id, "slot": slot, "input": {"type": "text", "text": text},
            "output": {"speech": options["speech"]}, "interrupt": False,
            "retention": options["retention"], "tools": options["tools"],
        }, correlation_id=cid)).data or {}
    except (errors.RequestTimeout, errors.DeviceOffline):
        return _unknown({"request_id": request_id}, "Submission outcome unknown; message was not retried")
    turn_id = snapshot.get("turn_id")
    if not isinstance(turn_id, str) or not turn_id:
        return _unknown({"request_id": request_id}, "CODIE returned no turn ID; message was not retried")

    async def read() -> dict[str, Any]:
        return (await d.client.get(_TURNS + quote(turn_id, safe=""), correlation_id=cid)).data or {}

    snapshot, finished = await _follow(read, snapshot, timeout)
    data = _turn_data(turn_id, request_id, snapshot)
    if finished is None:
        return _unknown(data, "Turn status unavailable; message was not retried")
    if not finished:
        return _unknown(data, "Turn still pending; message was not retried. Use agent.status or agent.cancel.", "timeout")
    return snapshot["state"], data, snapshot.get("error")


async def _agent_status(d: Device, p: dict[str, Any], cid: str):
    """The current state of a turn this pairing created (accepted while it is still running)."""
    turn_id = _task_id(p, "turn_id")
    try:
        snapshot = (await d.client.get(_TURNS + quote(turn_id, safe=""), correlation_id=cid)).data or {}
    except errors.Unsupported:
        return _unknown({"turn_id": turn_id}, "CODIE no longer has this turn (expired, restarted, or not ours)")
    state = snapshot.get("state")
    return (state if state in _TERMINAL else "accepted"), _turn_data(turn_id, None, snapshot), snapshot.get("error")


async def _agent_cancel(d: Device, p: dict[str, Any], cid: str):
    """Cancel a turn. Acceptance isn't proof it stopped: the result is the state actually observed."""
    turn_id = _task_id(p, "turn_id")

    async def read() -> dict[str, Any]:
        return (await d.client.get(_TURNS + quote(turn_id, safe=""), correlation_id=cid)).data or {}

    try:
        snapshot = (await d.client.post(_TURNS + quote(turn_id, safe="") + "/cancel", correlation_id=cid)).data or {}
    except errors.Conflict:
        return await _agent_status(d, p, cid)  # already finished: report how
    except errors.Unsupported:
        return _unknown({"turn_id": turn_id}, "CODIE no longer has this turn (expired, restarted, or not ours)")
    except (errors.RequestTimeout, errors.DeviceOffline):
        return _unknown({"turn_id": turn_id}, "Cancel outcome unknown; it was not retried")
    snapshot, finished = await _follow(read, snapshot, 10)
    data = _turn_data(turn_id, None, snapshot)
    if finished is None:
        return _unknown(data, "Turn status unavailable after cancelling")
    return (snapshot["state"] if finished else "accepted"), data, snapshot.get("error")


async def _conversation_state(d: Device, p: dict[str, Any], cid: str):
    data = (await d.client.get("/data/user/conversation/state", correlation_id=cid)).data or {}
    return "completed", {"state": data.get("state"), "updated_at_ms": data.get("updated_at_ms")}, None


async def _voice_say(d: Device, p: dict[str, Any], cid: str):
    """Speak exact text in CODIE's voice: no model, nothing written to chat history."""
    text = _text(p, 16000)
    wait = p.get("wait", True)
    if not isinstance(wait, bool):
        raise errors.InvalidRequest("'wait' must be true or false")
    timeout = _timeout(p, 60)
    slot = await _current_slot(d)
    request_id = _native_request_id(d, "voice.say", cid)
    try:
        snapshot = (await d.client.post(_UTTERANCES.rstrip("/"), json={"request_id": request_id, "slot": slot, "text": text},
                                        correlation_id=cid)).data or {}
    except (errors.RequestTimeout, errors.DeviceOffline):
        return _unknown({"request_id": request_id}, "Submission outcome unknown; it was not retried")
    utterance_id = snapshot.get("utterance_id")
    if not isinstance(utterance_id, str) or not utterance_id:
        return _unknown({"request_id": request_id}, "CODIE returned no utterance ID; it was not retried")
    if not wait:
        state = snapshot.get("state")
        return (state if state in _TERMINAL else "accepted"), _utterance_data(utterance_id, snapshot), snapshot.get("error")

    async def read() -> dict[str, Any]:
        return (await d.client.get(_UTTERANCES + quote(utterance_id, safe=""), correlation_id=cid)).data or {}

    snapshot, finished = await _follow(read, snapshot, timeout)
    data = _utterance_data(utterance_id, snapshot)
    if finished is None:
        return _unknown(data, "Speech status unavailable; it was not retried")
    return (snapshot["state"] if finished else "accepted"), data, snapshot.get("error")


async def _voice_say_status(d: Device, p: dict[str, Any], cid: str):
    utterance_id = _task_id(p, "utterance_id")
    try:
        snapshot = (await d.client.get(_UTTERANCES + quote(utterance_id, safe=""), correlation_id=cid)).data or {}
    except errors.Unsupported:
        return _unknown({"utterance_id": utterance_id}, "CODIE no longer has this speech task (expired, restarted, or not ours)")
    state = snapshot.get("state")
    return (state if state in _TERMINAL else "accepted"), _utterance_data(utterance_id, snapshot), snapshot.get("error")


async def _voice_say_cancel(d: Device, p: dict[str, Any], cid: str):
    utterance_id = _task_id(p, "utterance_id")

    async def read() -> dict[str, Any]:
        return (await d.client.get(_UTTERANCES + quote(utterance_id, safe=""), correlation_id=cid)).data or {}

    try:
        snapshot = (await d.client.post(_UTTERANCES + quote(utterance_id, safe="") + "/cancel", correlation_id=cid)).data or {}
    except errors.Conflict:
        return await _voice_say_status(d, p, cid)  # already finished: report how
    except errors.Unsupported:
        return _unknown({"utterance_id": utterance_id}, "CODIE no longer has this speech task (expired, restarted, or not ours)")
    except (errors.RequestTimeout, errors.DeviceOffline):
        return _unknown({"utterance_id": utterance_id}, "Cancel outcome unknown; it was not retried")
    snapshot, finished = await _follow(read, snapshot, 10)
    data = _utterance_data(utterance_id, snapshot)
    if finished is None:
        return _unknown(data, "Speech status unavailable after cancelling")
    return (snapshot["state"] if finished else "accepted"), data, snapshot.get("error")


async def _media_status(d: Device, p: dict[str, Any], cid: str):
    """The state of a media session (e.g. after voice.play returned accepted)."""
    session_id = _task_id(p, "session_id")
    try:
        session = await d.media.session(quote(session_id, safe=""))
    except errors.Unsupported:
        return _unknown({"session_id": session_id, "session": None}, "The session no longer exists")
    final = _final_state(session, session_id in d.media._cancelled)
    return final or "accepted", {"session_id": session_id, "session": session}, session.get("error")


async def _voice_play(d: Device, p: dict[str, Any], cid: str):
    return _playback(await d.media.play(
        _b64(p, "audio_base64"), p.get("content_type", "audio/wav"), volume=p.get("volume"), muted=p.get("muted"),
        wait=p.get("wait", True), timeout=p.get("timeout"), replace=bool(p.get("replace", False)), correlation_id=cid))


async def _media_cancel(d: Device, p: dict[str, Any], cid: str):
    if not p.get("session_id"):
        raise errors.InvalidRequest("'session_id' is required")
    return _playback(await d.media.cancel(p["session_id"], correlation_id=cid))


async def _screen_image(d: Device, p: dict[str, Any], cid: str):
    return _playback(await d.media.show_image(_b64(p, "image_base64"), p.get("content_type", "image/png"),
                                              seconds=p.get("seconds"), layout=p.get("layout"), correlation_id=cid))


def _simple(call: Callable[[Device, dict[str, Any], str], Awaitable[Any]]) -> Handler:
    async def run(d: Device, p: dict[str, Any], cid: str):
        return "completed", await call(d, p, cid), None
    return run


def _require(p: dict[str, Any], key: str) -> Any:
    if key not in p:
        raise errors.InvalidRequest(f"'{key}' is required")
    return p[key]


async def _expression_test(d: Device, p: dict[str, Any], cid: str):
    await d.body.test_expression(_require(p, "key"), float(p.get("seconds", 1.5)), correlation_id=cid)
    return "completed", {"key": p["key"]}, None


COMMANDS: dict[str, Handler] = {
    "agent.message": _agent_message,
    "agent.status": _agent_status,
    "agent.cancel": _agent_cancel,
    "conversation.state": _conversation_state,
    "voice.capture": _voice_capture,
    "voice.play": _voice_play,
    "voice.say": _voice_say,
    "voice.say.status": _voice_say_status,
    "voice.say.cancel": _voice_say_cancel,
    "media.status": _media_status,
    "media.cancel": _media_cancel,
    "screen.image": _screen_image,
    "screen.power": _simple(lambda d, p, c: d.body.set_screen(bool(_require(p, "on")), correlation_id=c)),
    "screen.brightness": _simple(lambda d, p, c: d.body.set_brightness(int(_require(p, "level")), correlation_id=c)),
    "device.state": _simple(lambda d, p, c: d.body.device_state()),
    "character.switch": _simple(lambda d, p, c: d.body.switch_slot(int(_require(p, "slot_number")), correlation_id=c)),
    "character.outfit": _simple(lambda d, p, c: d.body.apply_outfit(int(_require(p, "selected_cloth")), correlation_id=c)),
    "lights.switch": _simple(lambda d, p, c: d.body.set_light_switch(enabled=p.get("enabled"), music=p.get("music"),
                                                                       normal=p.get("normal"), correlation_id=c)),
    "lights.apply": _simple(lambda d, p, c: d.body.apply_light(_require(p, "project_id"), correlation_id=c)),
    "lights.preview": _simple(lambda d, p, c: d.body.preview_light(_require(p, "project_id"), correlation_id=c)),
    "lights.stop": _simple(lambda d, p, c: d.body.stop_light_preview(correlation_id=c)),
    "animation.find": _simple(lambda d, p, c: d.body.find_animations(context=p.get("context"), name=p.get("name"),
                                                                       kind=p.get("kind"))),
    "animation.preview": _simple(lambda d, p, c: d.body.preview_animation(str(_require(p, "animation_id")), correlation_id=c)),
    "morph.preview": _simple(lambda d, p, c: d.body.preview_morph(_require(p, "ref"), float(_require(p, "value")), correlation_id=c)),
    "morph.reset": _simple(lambda d, p, c: d.body.reset_morph(p["ref"], correlation_id=c) if p.get("ref")
                           else d.body.reset_morphs(correlation_id=c)),
    "expression.test": _expression_test,
    "proactive.suspend": _simple(lambda d, p, c: d.proactive.suspend(correlation_id=c)),
    "proactive.restore": _simple(lambda d, p, c: d.proactive.restore(correlation_id=c)),
}


class HostLease:
    """For an app that talks to the Open27 service: lead a device with a lease and keep it alive.

    ``async with HostLease("http://127.0.0.1:2727", token, device_id, lease_s=30): ...`` hands control to
    the app, checks in every third of the lease, and hands control back to CODIE on exit. If the app
    crashes or hangs, the check-ins stop and the service hands control back by itself once the lease
    runs out, so CODIE isn't left with its own behaviour switched off and nothing driving it.
    """

    def __init__(self, base_url: str, token: str, device_id: str, *, lease_s: int = 30,
                 transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.device_id, self.lease_s = device_id, lease_s
        self._http = httpx.AsyncClient(base_url=base_url, headers={"Authorization": f"Bearer {token}"},
                                       transport=transport, timeout=10)
        self._task: Any = None
        self.failures = 0

    async def __aenter__(self) -> "HostLease":
        r = await self._http.put(f"/v1/devices/{self.device_id}/in-charge", json={"who": "app", "lease_s": self.lease_s})
        r.raise_for_status()
        import asyncio

        self._task = asyncio.create_task(self._keep_alive())
        return self

    async def heartbeat(self) -> dict[str, Any]:
        r = await self._http.post(f"/v1/devices/{self.device_id}/in-charge/heartbeat")
        r.raise_for_status()
        return r.json()

    async def _keep_alive(self) -> None:
        import asyncio

        while True:
            await asyncio.sleep(max(1.0, self.lease_s / 3))
            try:
                await self.heartbeat()
                self.failures = 0
            except httpx.HTTPError:
                self.failures += 1  # the service may be restarting; the lease covers a missed beat or two

    async def __aexit__(self, *exc: Any) -> None:
        import asyncio
        import contextlib

        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
        with contextlib.suppress(httpx.HTTPError):
            await self._http.put(f"/v1/devices/{self.device_id}/in-charge", json={"who": "codie"})
        await self._http.aclose()
