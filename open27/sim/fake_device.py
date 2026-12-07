# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
#
# Copyright (c) 2026 Square Beret

"""A simulated CODE27 device.

It implements pairing, LocalHMAC verification (timestamp window, nonce reuse,
body hash, payload mode, revoked credentials, session expiry), the body-mode
endpoints (recording, media sessions, proactive config, character, lights,
screen, animation, morph, expression), native text turns, conversation state
and standalone speech, the events WebSocket, and failure injection. It runs in-process:

* HTTP: pass ``device.transport()`` to :class:`open27.DeviceClient`
  (an ``httpx.MockTransport``);
* events: pass ``device.events.connect`` as the stream's ``connect`` factory.

Response shapes follow the specification and, where observed, a real device
(firmware 261125204). Behaviour the specification leaves open (error codes
for a bad pairing code, exact close reasons) is the simulator's own choice and
is marked as such. Real-device behaviour wins whenever they differ.
"""

from __future__ import annotations

import asyncio
import base64
import copy
import json
import re
import secrets
import time
import uuid
from dataclasses import dataclass, field
from email.parser import BytesParser
from email.policy import default as email_policy
from email.utils import formatdate
from typing import Any, Awaitable, Callable
from urllib.parse import parse_qsl, urlsplit

import httpx

from ..transport import signing
from ..transport.signing import DEFAULT_PROFILE, SigningProfile

API_PREFIX = "/v1/api"
UNSIGNED_PATHS = {"/auth/ping", "/auth/bootstrap", "/auth/pair/request", "/auth/pair/confirm", "/auth/pair/cancel"}

# A 0.1 s silent mono 16 kHz WAV, used as recorded audio.
_SILENT_WAV = (
    b"RIFF" + (36 + 3200).to_bytes(4, "little") + b"WAVEfmt " + (16).to_bytes(4, "little")
    + (1).to_bytes(2, "little") + (1).to_bytes(2, "little") + (16000).to_bytes(4, "little")
    + (32000).to_bytes(4, "little") + (2).to_bytes(2, "little") + (16).to_bytes(2, "little")
    + b"data" + (3200).to_bytes(4, "little") + b"\x00" * 3200
)


class FakeHandshakeRejected(OSError):
    """Raised when the simulated WebSocket upgrade is refused."""

    def __init__(self, status_code: int, code: str) -> None:
        super().__init__(f"WebSocket upgrade rejected: HTTP {status_code} {code}")
        self.status_code = status_code
        self.code = code


@dataclass
class SimRequest:
    method: str
    path: str
    body: bytes
    content_type: str
    params: dict[str, str]
    json: Any = None
    form: dict[str, tuple[str | None, bytes]] = field(default_factory=dict)  # name -> (content type, bytes)
    query: dict[str, str] = field(default_factory=dict)


Handler = Callable[[SimRequest], "tuple[int, Any] | Awaitable[tuple[int, Any]]"]


@dataclass
class _Credential:
    local_secret: str
    session_id: str
    session_expires_at_ms: int | None
    scope: str
    revoked: bool = False


@dataclass
class _Injection:
    kind: str  # offline | timeout | busy | error
    remaining: int
    status: int = 500
    code: str | None = None
    path: str | None = None


def _error(code: str, message: str, *, retryable: bool = False) -> dict[str, Any]:
    return {"success": False, "code": code, "message": message, "retryable": retryable}


def _ok(data: Any) -> tuple[int, Any]:
    return 200, {"success": True, "data": data}


def _parse_multipart(body: bytes, content_type: str) -> dict[str, tuple[str | None, bytes]]:
    message = BytesParser(policy=email_policy).parsebytes(
        f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode() + body
    )
    parts: dict[str, tuple[str | None, bytes]] = {}
    for part in message.iter_parts():
        name = part.get_param("name", header="content-disposition")
        if name:
            parts[name] = (part.get_content_type(), part.get_payload(decode=True) or b"")
    return parts


def _default_proactive() -> dict[str, Any]:
    trig = lambda **kw: {"enabled": True, **kw}  # noqa: E731
    return {
        "enabled": True,
        "triggers": {
            "time_greeting": trig(morning_start_hour=8, morning_end_hour=10, night_start_hour=22, night_end_hour=24, cooldown_seconds=43200),
            "idle_recovery": trig(idle_threshold_seconds=3600, cooldown_seconds=21600),
            "outfit_changed": trig(cooldown_seconds=10),
            "character_changed": trig(cooldown_seconds=10),
            "vision_smile": trig(cooldown_seconds=300),
            "vision_proximity": trig(cooldown_seconds=300),
            "vision_gesture": trig(cooldown_seconds=5),
        },
        "inhibitors": {"silent_period": {"enabled": True, "start_hour": 0, "end_hour": 7}, "darkness": {"enabled": True}},
        "runtime": {"cooldown_enabled": True, "state_inhibitor_enabled": True, "fallback_cooldown_seconds": 600,
                    "luma_threshold": 40, "vision_confirm_frames": 2},
    }


class FakeDevice:
    """An in-process stand-in for a CODE27 device."""

    def __init__(
        self,
        *,
        user_id: str = "sim-user",
        device_id: str = "sim-device",
        name: str = "Simulated CODIE",
        version: str = "1.6.0",
        logged_in: bool = True,
        profile: SigningProfile = DEFAULT_PROFILE,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.user_id = user_id
        self.device_id = device_id
        self.name = name
        self.version = version
        self.logged_in = logged_in
        self.profile = profile
        self.clock = clock
        self.offline = False
        self.requests: list[tuple[str, str]] = []
        self.feature_flags: dict[str, bool] = {"lab.custom_animations": False, "character.life": False}
        self._credentials: list[_Credential] = []
        self._seen_nonces: set[str] = set()
        self._challenge: dict[str, Any] | None = None
        self._injections: list[_Injection] = []
        self.routes: dict[tuple[str, str], Handler] = {}
        self._patterns: list[tuple[str, re.Pattern[str], Handler]] = []
        self.events = FakeEventHub(self)
        self._init_body_state()
        self._register_defaults()

    # ----- test controls -------------------------------------------------
    @property
    def displayed_code(self) -> str | None:
        """The six-digit code currently shown on the (simulated) screen."""
        return self._challenge["code"] if self._challenge else None

    def revoke(self) -> None:
        """Revoke every issued credential, as if the user removed the app on the device."""
        for cred in self._credentials:
            cred.revoked = True

    def expire_sessions(self) -> None:
        """Expire every session-scoped credential (e.g. a device service restart)."""
        for cred in self._credentials:
            if cred.scope == "session":
                cred.session_expires_at_ms = 0

    def inject(self, kind: str, *, count: int = 1, status: int = 500, code: str | None = None, path: str | None = None) -> None:
        """Make the next ``count`` requests (optionally only to ``path``, relative to /v1/api) fail.

        ``kind``: ``offline`` (connection refused), ``timeout`` (no response),
        ``busy`` (409 DEVICE_BUSY) or ``error`` (``status``/``code``).
        """
        if kind not in {"offline", "timeout", "busy", "error"}:
            raise ValueError(kind)
        self._injections.append(_Injection(kind, count, status, code, path))

    def request_count(self, method: str, path: str) -> int:
        return sum(1 for m, p in self.requests if m == method.upper() and p == path)

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self._handle)

    def route(self, method: str, path: str, handler: Handler) -> None:
        """Register or replace an endpoint (``path`` relative to ``/v1/api``; ``{name}`` segments allowed)."""
        if "{" in path:
            regex = re.compile("^" + re.sub(r"\{(\w+)\}", r"(?P<\1>[^/]+)", path) + "$")
            self._patterns = [p for p in self._patterns if not (p[0] == method.upper() and p[1].pattern == regex.pattern)]
            self._patterns.append((method.upper(), regex, handler))
        else:
            self.routes[(method.upper(), path)] = handler

    # ----- HTTP ----------------------------------------------------------
    def _respond(self, status: int, payload: Any) -> httpx.Response:
        return httpx.Response(status, json=payload, headers={"Date": formatdate(self.clock(), usegmt=True)})

    def _next_injection(self, rel: str) -> _Injection | None:
        self._injections = [i for i in self._injections if i.remaining > 0]
        for injection in self._injections:
            if injection.path is None or injection.path == rel:
                injection.remaining -= 1
                return injection
        return None

    def _lookup(self, method: str, rel: str) -> tuple[Handler | None, dict[str, str]]:
        handler = self.routes.get((method, rel))
        if handler:
            return handler, {}
        for m, regex, h in self._patterns:
            match = regex.match(rel) if m == method else None
            if match:
                return h, match.groupdict()
        return None, {}

    async def _handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.requests.append((request.method, path))
        rel = path[len(API_PREFIX):] if path.startswith(API_PREFIX) else None
        if self.offline:
            raise httpx.ConnectError("Simulated device offline", request=request)
        injection = self._next_injection(rel or path)
        if injection and injection.kind == "offline":
            raise httpx.ConnectError("Simulated device offline", request=request)
        if injection and injection.kind == "timeout":
            raise httpx.ReadTimeout("Simulated timeout", request=request)
        if rel is None:
            return self._respond(404, _error("NOT_FOUND", "Unknown path"))
        body = request.content or b""
        content_type = request.headers.get("content-type") or ""

        if rel not in UNSIGNED_PATHS:
            rejected = self._verify_http(request, body, content_type)
            if rejected:
                return self._respond(*rejected)

        if injection and injection.kind == "busy":
            return self._respond(409, _error("DEVICE_BUSY", "Device is busy", retryable=True))
        if injection and injection.kind == "error":
            return self._respond(injection.status, _error(injection.code or "INTERNAL", "Injected error"))

        handler, params = self._lookup(request.method, rel)
        if handler is None:
            return self._respond(404, _error("NOT_FOUND", "Unknown endpoint"))
        rq = SimRequest(request.method, rel, body, content_type, params, query=dict(request.url.params))
        try:
            if content_type.startswith("multipart/"):
                rq.form = _parse_multipart(body, content_type)
            elif body:
                rq.json = json.loads(body)
        except ValueError:
            return self._respond(400, _error("INVALID_BODY", "Body could not be parsed"))
        result = handler(rq)
        if asyncio.iscoroutine(result):
            result = await result
        status, response = result
        return self._respond(status, response)

    def _verify_http(self, request: httpx.Request, body: bytes, content_type: str) -> tuple[int, Any] | None:
        h = request.headers
        fields = {
            "signature": h.get(signing.HEADER_SIG),
            "timestamp": h.get(signing.HEADER_TIMESTAMP),
            "nonce": h.get(signing.HEADER_NONCE),
            "payload_mode": h.get(signing.HEADER_PAYLOAD_MODE),
            "body_sha256": h.get(signing.HEADER_BODY_HASH),
            "user_id": h.get(signing.HEADER_USER_ID),
        }
        if not body:
            expected_mode: str | None = self.profile.payload_empty
        elif content_type.startswith("multipart/"):
            expected_mode = self.profile.payload_multipart
        elif "json" in content_type:
            expected_mode = self.profile.payload_json
        else:
            expected_mode = None
        return self._verify(request.method, request.url.path, fields, h.get(signing.HEADER_SESSION_ID) or "",
                            body=body, expected_mode=expected_mode)

    def _verify(
        self,
        method: str,
        path: str,
        fields: dict[str, str | None],
        session_id: str,
        *,
        body: bytes,
        expected_mode: str | None,
    ) -> tuple[int, Any] | None:
        if any(v is None for v in fields.values()):
            return 401, _error("UNAUTHORIZED", "Missing signature headers")
        try:
            skew = abs(self.clock() - int(fields["timestamp"]))  # type: ignore[arg-type]
        except ValueError:
            return 401, _error("INVALID_SIGNATURE", "Bad timestamp")
        if skew > signing.MAX_SKEW_SECONDS:
            return 401, _error("REQUEST_EXPIRED", "Timestamp outside the allowed window")
        if fields["user_id"] != self.user_id:
            return 401, _error("LOCAL_USER_MISMATCH", "Unknown user")
        multipart = expected_mode is not None and expected_mode == self.profile.payload_multipart
        expected_hash = self.profile.multipart_body_hash if multipart else signing.body_hash(body)
        if fields["body_sha256"] != expected_hash:
            if multipart:  # as the real device answers
                return 401, _error("INVALID_SIGNATURE", "Signature verification failed: invalid multipart body hash")
            return 400, _error("INVALID_BODY", "Body hash does not match the body")
        if expected_mode is not None and fields["payload_mode"] != expected_mode:
            return 400, _error("PAYLOAD_MODE_MISMATCH", "Payload mode does not match the body")
        if not self._credentials:
            return 401, _error("LOCAL_SECRET_NOT_INITIALIZED", "Not paired")
        match = next(
            (c for c in self._credentials if signing.verify(c.local_secret, method, path, **fields)),  # type: ignore[arg-type]
            None,
        )
        if match is None:
            return 401, _error("INVALID_SIGNATURE", "Signature does not match")
        if match.revoked:
            return 401, _error("LOCAL_SECRET_MISMATCH", "Credentials were revoked")
        if fields["nonce"] in self._seen_nonces:
            return 401, _error("NONCE_REUSED", "Nonce already used")
        self._seen_nonces.add(fields["nonce"])  # type: ignore[arg-type]
        if match.scope == "session":
            if session_id != match.session_id:
                return 401, _error("LOCAL_SESSION_EXPIRED", "Session ID missing or wrong")
            if match.session_expires_at_ms is not None and self.clock() * 1000 > match.session_expires_at_ms:
                return 401, _error("LOCAL_SESSION_EXPIRED", "Session expired")
        return None

    # ----- pairing and system -------------------------------------------
    def _register_defaults(self) -> None:
        r = self.route
        r("GET", "/auth/ping", lambda rq: _ok("pong"))
        r("GET", "/auth/bootstrap", self._bootstrap)
        r("POST", "/auth/pair/request", self._pair_request)
        r("POST", "/auth/pair/confirm", self._pair_confirm)
        r("POST", "/auth/pair/cancel", self._pair_cancel)
        r("GET", "/data/user/system", lambda rq: _ok({
            "user_id": self.user_id, "language": "en", "ai_language": "en", "build_type": "release",
            "feature_tag": "release", "capabilities": dict(self.feature_flags),
        }))
        self._register_body_routes()
        self._register_ai_routes()
        self._register_chat_routes()

    def _bootstrap(self, rq: SimRequest) -> tuple[int, Any]:
        return _ok({"user_id": self.user_id, "language": "en", "ai_language": "en", "device_logged_in": self.logged_in})

    def _pair_request(self, rq: SimRequest) -> tuple[int, Any]:
        if not self.logged_in:
            return 403, _error("DEVICE_NOT_LOGGED_IN", "The device must be logged in")  # simulator's choice of code
        self._challenge = {
            "challenge_id": uuid.uuid4().hex,
            "code": f"{secrets.randbelow(1_000_000):06d}",
            "expires_at_ms": int((self.clock() + 300) * 1000),
        }
        return _ok({"challenge_id": self._challenge["challenge_id"], "expires_at_ms": self._challenge["expires_at_ms"]})

    def _pair_confirm(self, rq: SimRequest) -> tuple[int, Any]:
        payload = rq.json or {}
        challenge = self._challenge
        if not challenge or payload.get("challenge_id") != challenge["challenge_id"]:
            return 400, _error("PAIRING_CHALLENGE_UNKNOWN", "Unknown pairing request")  # simulator's choice
        if self.clock() * 1000 > challenge["expires_at_ms"]:
            self._challenge = None
            return 400, _error("PAIRING_EXPIRED", "Pairing request expired")  # simulator's choice
        if payload.get("pairing_code") != challenge["code"]:
            return 401, _error("PAIRING_CODE_INVALID", "Wrong pairing code")  # simulator's choice
        scope = payload.get("auth_scope") or "permanent"
        session_id = uuid.uuid4().hex if scope == "session" else ""
        expires = int((self.clock() + 12 * 3600) * 1000) if scope == "session" else None
        cred = _Credential(secrets.token_hex(32), session_id, expires, scope)
        self._credentials.append(cred)
        self._challenge = None
        return _ok({
            "auth_scope": scope, "challenge_id": payload["challenge_id"], "device_id": self.device_id,
            "local_secret": cred.local_secret, "local_session_id": session_id,
            "local_session_expires_at_ms": expires or 0, "name": self.name, "version": self.version,
        })

    def _pair_cancel(self, rq: SimRequest) -> tuple[int, Any]:
        payload = rq.json or {}
        transitioned = bool(self._challenge and payload.get("challenge_id") == self._challenge["challenge_id"])
        if transitioned:
            self._challenge = None
        return _ok({"transitioned": transitioned})

    # ----- body-mode state ----------------------------------------------
    def _init_body_state(self) -> None:
        self.brightness = {"level": 50, "writable": True}
        self.screen_on = True
        self.proactive = _default_proactive()
        self.lights = {"enabled": True, "musicEnabled": True, "normalEnabled": True}
        self.light_projects = [{"id": "project_sim_1", "name": "Sim pulse", "version": 1, "mode": "normal", "ledCount": 17, "durationMs": 3000}]
        self.applied_light = {"projectId": "", "sourceType": "template", "sourceId": "reactive-neon-pulse"}
        self.light_preview: str | None = None
        self.characters = [
            {"slot_number": 1, "name": "Sim One", "selected_cloth": 1, "available_cloths": "1,2,3", "link_other_original_cloth": ""},
            {"slot_number": 2, "name": "Sim Two", "selected_cloth": 2, "available_cloths": "1,2", "link_other_original_cloth": ""},
        ]
        self.slot = 1
        # chat history (CR25): records of every slot, oldest first, as GET /data/user/chat/history returns them
        self.chat: list[dict[str, Any]] = []
        self.chat_seq = 0
        self.loading_polls_remaining = 0
        self.fail_next_load = False
        self.model_polls_to_load = 2
        self.morphs = [{"ref": {"semantic": 1, "node_name": "Body", "morph_name": "smile"}, "value": 0.0},
                       {"ref": {"semantic": 1, "node_name": "Body", "morph_name": "blink"}, "value": 0.0}]
        self._new_load_generation()
        self.load_error = False
        # recording
        self.record_active = False
        self.record_audio: bytes | None = None
        self.record_session = ""
        # media
        self.media: dict[str, dict[str, Any]] = {}
        self.media_mode = "complete"  # complete | vanish | fail | hang
        self.media_polls_to_finish = 1
        self.visual_unavailable_reason: str | None = None
        # animation / expression
        self.animation_entries = [
            {"source_id": "builtin:body", "kind": "body", "animation_id": "1", "name": "calm idle", "contexts": ["calm"], "usages": [], "posture": 1, "duration_seconds": 4.0, "preference": {"user_tags": None, "selection_boost": ""}},
            {"source_id": "builtin:body", "kind": "body", "animation_id": "2", "name": "talk gesture", "contexts": ["talk", "relaxed"], "usages": [], "posture": 1, "duration_seconds": 3.0, "preference": {"user_tags": None, "selection_boost": ""}},
            {"source_id": "builtin:body", "kind": "body", "animation_id": "3", "name": "happy dance", "contexts": ["dance_groove"], "usages": [4], "posture": 1, "duration_seconds": 8.0, "preference": {"user_tags": None, "selection_boost": ""}},
        ]
        self.animation_previews: list[str] = []
        self.user_generation = "0"
        self.expression_channels = [
            {"key": "happy", "supported": True, "manual": False, "disabled": False, "automatic": [], "effective": [], "warning": "", "bone_driven": False},
            {"key": "aa", "supported": False, "manual": False, "disabled": False, "automatic": [], "effective": [], "warning": "", "bone_driven": False},
        ]
        self.expression_owner = ""
        self.expression_tests: list[str] = []
        self._init_ai_state()
        self._init_chat_state()

    def _new_load_generation(self) -> None:
        self.load_generation = uuid.uuid4().hex

    def model_state(self) -> dict[str, Any]:
        character = next(c for c in self.characters if c["slot_number"] == self.slot)
        return {
            "slot_number": self.slot, "cloth_number": character["selected_cloth"], "name": character["name"],
            "load_generation": self.load_generation, "version": 1, "loading": self.loading_polls_remaining > 0,
            "load_error": self.load_error, "height_m": 1.6, "morph_ready": self.loading_polls_remaining == 0,
            "morphs": copy.deepcopy(self.morphs), "min_height_m": 0.7, "max_height_m": 2.4,
        }

    def topic_state(self, topic: str) -> Any:
        """Current state sent right after a subscribe, as a real device does (None if the topic has none)."""
        if topic == "character_model":
            return self.model_state()
        if topic == "chat_history":
            return {"event": "sync", "version": 1, "changed_at_ms": 0, "scope": "current_user"}
        return None

    def _register_body_routes(self) -> None:
        r = self.route
        # screen and device
        r("GET", "/data/user/device/brightness", lambda rq: _ok(dict(self.brightness)))
        r("PUT", "/data/user/device/brightness", self._set_brightness)
        r("GET", "/data/user/device/screen", lambda rq: _ok({"on": self.screen_on, "channels": [], "command_sent": False}))
        r("PUT", "/data/user/device/screen", self._set_screen)
        r("GET", "/data/user/device/state", lambda rq: _ok({"screen_on": self.screen_on, "locked": False, "conversation_blocked": False, "game_mode": "CHARACTER", "sub_mode": ""}))
        # proactive
        r("GET", "/data/user/proactive/config", lambda rq: _ok({"config": copy.deepcopy(self.proactive)}))
        r("PUT", "/data/user/proactive/config", self._set_proactive)
        # lights
        r("GET", "/data/user/light-master-switch", lambda rq: _ok(dict(self.lights)))
        r("POST", "/data/user/light-master-switch", self._set_lights)
        r("GET", "/data/user/light-projects", lambda rq: _ok(copy.deepcopy(self.light_projects)))
        r("GET", "/data/user/light-projects/applied", lambda rq: _ok(dict(self.applied_light)))
        r("POST", "/data/user/light-projects/{projectId}/apply", self._apply_light)
        r("POST", "/data/user/light-projects/preview", self._preview_light)
        r("POST", "/data/user/light-projects/preview/stop", self._stop_light)
        # character
        r("GET", "/data/user/character/list", lambda rq: _ok(copy.deepcopy(self.characters)))
        r("GET", "/data/user/slot", lambda rq: _ok({"slot_number": self.slot, "selected_cloth": self.model_state()["cloth_number"], "version": f"{self.slot}"}))
        r("PUT", "/data/user/slot", self._set_slot)
        r("POST", "/data/user/character/outfit/apply", self._apply_outfit)
        r("GET", "/data/user/chat/history", self._chat_history)
        r("DELETE", "/data/user/chat/history/items", self._delete_chat_items)
        r("GET", "/data/user/character/model", self._get_model)
        r("POST", "/data/user/character/model/control", self._model_control)
        # recording
        r("POST", "/data/user/voice_clone/device_record/start", self._record_start)
        r("GET", "/data/user/voice_clone/device_record/state", lambda rq: _ok({"session_id": self.record_session, "active": self.record_active, "audio_format": "wav"}))
        r("POST", "/data/user/voice_clone/device_record/stop", self._record_stop)
        # media
        r("GET", "/data/user/media/capabilities", lambda rq: _ok({"formats": {"audio": ["audio/mpeg", "audio/wav"], "image": ["image/jpeg", "image/png"], "video": ["video/mp4"]}, "persistent": False}))
        r("GET", "/data/user/media/sessions", self._list_media)
        r("POST", "/data/user/media/sessions", self._create_media)
        r("GET", "/data/user/media/sessions/{session_id}", self._get_media)
        r("DELETE", "/data/user/media/sessions/{session_id}", self._close_media)
        r("POST", "/data/user/media/sessions/{session_id}/actions", self._media_action)
        # animation and expression
        r("GET", "/data/user/character/model/animation-bindings", lambda rq: _ok(self._animation_library()))
        r("POST", "/data/user/character/model/animation-bindings", self._animation_post)
        r("GET", "/data/user/character/model/expression-bindings", lambda rq: _ok(self._expression_state()))
        r("POST", "/data/user/character/model/expression-bindings", self._expression_post)

    # ----- native turns, conversation state and standalone speech ---------
    # Turns and utterances advance one step per status read. ``chat_mode`` /
    # ``utterance_mode``: complete | fail | hang. What a turn leaves behind follows
    # its ``retention``: none keeps nothing, chat keeps history, full also adds a
    # memory card. Utterances never touch history.
    def _init_chat_state(self) -> None:
        self.conversation_state = "Idle"
        self.turns: dict[str, dict[str, Any]] = {}
        self.utterances: dict[str, dict[str, Any]] = {}
        self.task_requests: dict[str, tuple[str, str, str]] = {}  # request_id -> (kind, content key, task id)
        self.chat_history: list[dict[str, Any]] = []
        self.memory_cards: list[dict[str, Any]] = []
        self.chat_mode = "complete"
        self.utterance_mode = "complete"
        self.turn_steps = 2
        self.utterance_steps = 2

    def _register_chat_routes(self) -> None:
        r = self.route
        r("GET", "/data/user/conversation/state", lambda rq: _ok({"state": self.conversation_state,
                                                                  "updated_at_ms": int(self.clock() * 1000)}))
        r("POST", "/data/user/chat/turns", self._create_turn)
        r("GET", "/data/user/chat/turns/{turn_id}", self._get_turn)
        r("POST", "/data/user/chat/turns/{turn_id}/cancel", self._cancel_turn)
        r("POST", "/data/user/tts/utterances", self._create_utterance)
        r("GET", "/data/user/tts/utterances/{utterance_id}", self._get_utterance)
        r("POST", "/data/user/tts/utterances/{utterance_id}/cancel", self._cancel_utterance)

    def _task_stamp(self) -> int:
        return int(self.clock() * 1000)

    def _reuse(self, kind: str, request_id: Any, key: str) -> tuple[int, Any] | str | None:
        """An existing task for this request ID (200), a 409 for changed content, or None for a new one."""
        try:
            uuid.UUID(str(request_id))
        except ValueError:
            return 400, _error("INVALID_INPUT", "request_id must be a UUID")
        seen = self.task_requests.get(str(request_id))
        if seen is None:
            return None
        if seen[0] != kind or seen[1] != key:
            return 409, _error("REQUEST_ID_CONFLICT", "request_id was used with different content")
        return seen[2]

    def _create_turn(self, rq: SimRequest) -> tuple[int, Any]:
        b = rq.json or {}
        inp, out = b.get("input") or {}, b.get("output") or {}
        text = str(inp.get("text") or "").strip()
        if inp.get("type") != "text" or not 1 <= len(text) <= 16000:
            return 400, _error("INVALID_INPUT", "text input needs 1-16000 characters")
        if out.get("speech") not in ("none", "device", "client") or b.get("retention", "full") not in ("full", "chat", "none") \
                or b.get("tools", "all") not in ("all", "none"):
            return 400, _error("INVALID_INPUT", "unsupported output, retention or tools value")
        if b.get("slot") != self.slot:
            return 409, _error("SLOT_MISMATCH", "slot is not the current slot")
        key = json.dumps(b, sort_keys=True)
        found = self._reuse("turn", b.get("request_id"), key)
        if isinstance(found, tuple):
            return found
        if isinstance(found, str):
            return _ok(self._public(self.turns[found]))
        turn_id = "turn_" + uuid.uuid4().hex[:12]
        busy = self.conversation_state != "Idle" and not b.get("interrupt", True)
        self.turns[turn_id] = {
            "turn_id": turn_id, "request_id": b["request_id"], "slot": self.slot, "input_type": "text",
            "output": {"speech": out["speech"]}, "state": "failed" if busy else "queued", "assistant_text": "",
            "transcript": None, "input_complete": True, "user_chat_ids": [], "assistant_chat_ids": [], "version": 1,
            "error": {"code": "DEVICE_BUSY", "message": "Device is busy", "retryable": True} if busy else None,
            "created_at_ms": self._task_stamp(), "updated_at_ms": self._task_stamp(),
            "_text": text, "_retention": b.get("retention", "full"), "_tools": b.get("tools", "all"), "_steps": 0,
        }
        self.task_requests[str(b["request_id"])] = ("turn", key, turn_id)
        return 202, {"success": True, "data": self._public(self.turns[turn_id])}

    def _finish_turn(self, turn: dict[str, Any]) -> None:
        reply = "Sim reply to: " + turn["_text"][:200]
        turn.update(state="completed", assistant_text=reply)
        if turn["_retention"] in ("chat", "full"):
            self.chat_history += [{"role": "user", "content": turn["_text"], "turn_id": turn["turn_id"]},
                                  {"role": "assistant", "content": reply, "turn_id": turn["turn_id"]}]
        if turn["_retention"] == "full":
            self.memory_cards.append({"title": "Sim memory", "source_turn": turn["turn_id"]})
        self.conversation_state = "Idle"

    def _get_turn(self, rq: SimRequest) -> tuple[int, Any]:
        turn = self.turns.get(rq.params["turn_id"])
        if turn is None:
            return 404, _error("NOT_FOUND", "Unknown turn")
        if turn["state"] == "cancelling":
            turn["state"] = "cancelled"
            self.conversation_state = "Idle"
        elif turn["state"] not in ("completed", "failed", "cancelled") and self.chat_mode != "hang":
            turn["_steps"] += 1
            if turn["_steps"] < self.turn_steps:
                talking = turn["output"]["speech"] == "device" and turn["_steps"] > 1
                turn["state"] = "responding" if talking else "thinking"
                self.conversation_state = "Talking" if talking else "Thinking"
            elif self.chat_mode == "fail":
                turn.update(state="failed", error={"code": "PROVIDER_ERROR", "message": "Simulated failure", "retryable": False})
                self.conversation_state = "Idle"
            else:
                self._finish_turn(turn)
        turn["version"] += 1
        turn["updated_at_ms"] = self._task_stamp()
        return _ok(self._public(turn))

    def _cancel_turn(self, rq: SimRequest) -> tuple[int, Any]:
        turn = self.turns.get(rq.params["turn_id"])
        if turn is None:
            return 404, _error("NOT_FOUND", "Unknown turn")
        if turn["state"] in ("completed", "failed"):
            return 409, _error("INVALID_TURN_STATE", "Turn already finished")
        if turn["state"] in ("cancelling", "cancelled"):
            return _ok(self._public(turn))
        turn["state"] = "cancelling"
        return 202, {"success": True, "data": self._public(turn)}

    def _create_utterance(self, rq: SimRequest) -> tuple[int, Any]:
        b = rq.json or {}
        if set(b) - {"request_id", "slot", "text"}:
            return 400, _error("INVALID_INPUT", "unknown fields")
        text = str(b.get("text") or "").strip()
        if not 1 <= len(text) <= 16000:
            return 400, _error("INVALID_INPUT", "text needs 1-16000 characters")
        if b.get("slot") != self.slot:
            return 409, _error("SLOT_MISMATCH", "slot is not the current slot")
        key = json.dumps(b, sort_keys=True)
        found = self._reuse("utterance", b.get("request_id"), key)
        if isinstance(found, tuple):
            return found
        if isinstance(found, str):
            return _ok(self._public(self.utterances[found]))
        if self.conversation_state != "Idle":
            return 409, _error("DEVICE_BUSY", "Device is busy", retryable=True)
        utterance_id = "utt_" + uuid.uuid4().hex[:12]
        self.utterances[utterance_id] = {
            "utterance_id": utterance_id, "request_id": b["request_id"], "slot": self.slot, "text": text,
            "state": "queued", "error": None, "version": 1, "created_at_ms": self._task_stamp(),
            "updated_at_ms": self._task_stamp(), "_steps": 0,
        }
        self.task_requests[str(b["request_id"])] = ("utterance", key, utterance_id)
        return 202, {"success": True, "data": self._public(self.utterances[utterance_id])}

    def _get_utterance(self, rq: SimRequest) -> tuple[int, Any]:
        u = self.utterances.get(rq.params["utterance_id"])
        if u is None:
            return 404, _error("NOT_FOUND", "Unknown utterance")
        if u["state"] == "cancelling":
            u["state"] = "cancelled"
            self.conversation_state = "Idle"
        elif u["state"] not in ("completed", "failed", "cancelled") and self.utterance_mode != "hang":
            u["_steps"] += 1
            if u["_steps"] < self.utterance_steps:
                u["state"] = "playing"
                self.conversation_state = "Talking"
            elif self.utterance_mode == "fail":
                u.update(state="failed", error={"code": "TTS_FAILED", "message": "Simulated failure", "retryable": False})
                self.conversation_state = "Idle"
            else:
                u["state"] = "completed"
                self.conversation_state = "Idle"
        u["version"] += 1
        u["updated_at_ms"] = self._task_stamp()
        return _ok(self._public(u))

    def _cancel_utterance(self, rq: SimRequest) -> tuple[int, Any]:
        u = self.utterances.get(rq.params["utterance_id"])
        if u is None:
            return 404, _error("NOT_FOUND", "Unknown utterance")
        if rq.body:
            return 400, _error("INVALID_INPUT", "body must be empty")
        if u["state"] in ("completed", "failed"):
            return 409, _error("INVALID_TURN_STATE", "Utterance already finished")
        if u["state"] in ("cancelling", "cancelled"):
            return _ok(self._public(u))
        u["state"] = "cancelling"
        return 202, {"success": True, "data": self._public(u)}

    # ----- AI configuration (your own AI model) ------------------------------
    def _init_ai_state(self) -> None:
        self.ai_backend = "cloud"
        self.ai_architecture = "chained"
        self.conversation_active = False  # True makes AI config writes return 409, as during a conversation
        stamp = "2026-01-01T00:00:00Z"
        route = lambda cap, target="company_cloud": {"capability": cap, "target_type": target, "profile_id": "", "api_format": "",  # noqa: E731
                                                    "model": "", "voice": "", "options_json": "{}", "updated_at": stamp}
        self.ai_routes = {c: route(c) for c in ("asr", "llm", "realtime_llm", "tts", "vlm")}
        self.ai_routes["pipeline_llm"] = route("pipeline_llm", "conversation")
        self.ai_profiles: dict[str, dict[str, Any]] = {}
        self.ai_profile_keys: dict[str, str] = {}  # write-only: never returned
        self.ai_last_error: dict[str, Any] = {}
        self.ai_route_writes: list[tuple[str, dict[str, Any]]] = []  # every route PUT, for tests
        self.ai_prompt_writes: list[str] = []  # Open27 must never write these
        # What a simulated model server answers; a base URL containing one of
        # ``unreachable_hosts`` behaves like a server CODIE can't reach.
        self.provider_models = ["sim-model", "sim-small"]
        self.unreachable_hosts = ["localhost", "127.0.0.1", "unreachable"]
        fmts = lambda llm: {"llm": llm, "vlm": llm}  # noqa: E731
        both = ["openai_responses", "openai_chat_completions"]
        tokens = lambda f: {"key": "max_output_tokens", "capability": "llm", "api_formats": f, "min": 1}  # noqa: E731
        effort = lambda f, c=("low", "medium", "high"): {"key": "reasoning_effort", "capability": "llm", "api_formats": f,  # noqa: E731
                                                          "choices": list(c)}
        search = lambda f: {"key": "web_search", "capability": "llm", "api_formats": f, "value_type": "boolean"}  # noqa: E731
        # route_options as the real device lists them (December 2026)
        self.ai_route_options = {
            "qwen": [tokens(["openai_chat_completions"]), effort(["openai_chat_completions"], ("none", "low", "medium", "high")),
                     {"key": "speed", "capability": "tts", "api_formats": ["qwen_realtime_tts"], "min": 0.5, "max": 2},
                     search(["openai_chat_completions"])],
            "custom_openai_compatible": [tokens(both), effort(both),
                                         {"key": "speed", "capability": "tts", "api_formats": ["openai_audio_speech"], "min": 0.25, "max": 4},
                                         search(["openai_responses"])],
            "xai": [tokens(both), effort(both), search(["openai_responses"])],
            "openai": [tokens(both), effort(both),
                       {"key": "speed", "capability": "tts", "api_formats": ["openai_audio_speech"], "min": 0.25, "max": 4},
                       search(["openai_responses"])],
            "anthropic": [tokens(["anthropic_messages"])],
        }
        self.ai_catalog = [
            # Like the real device: Qwen has an editable address (region) and sorts before "Custom".
            {"id": "qwen", "display_name": "Alibaba Cloud (Qwen)", "capabilities": ["asr", "vlm", "llm", "tts"],
             "capability_formats": fmts(["openai_chat_completions"]), "default_api_formats": {"llm": "openai_chat_completions"},
             "default_base_url": "https://dashscope-intl.aliyuncs.com", "editable_base_url": True, "status": "supported"},
            {"id": "custom_openai_compatible", "display_name": "Custom OpenAI-compatible", "capabilities": ["asr", "vlm", "llm", "tts"],
             "capability_formats": {**fmts(["openai_responses", "openai_chat_completions"]), "asr": ["openai_audio_transcriptions"], "tts": ["openai_audio_speech"]},
             "default_api_formats": {"llm": "openai_responses", "vlm": "openai_responses", "asr": "openai_audio_transcriptions", "tts": "openai_audio_speech"},
             "default_base_url": "", "editable_base_url": True, "status": "supported"},
            {"id": "xai", "display_name": "xAI (Grok)", "capabilities": ["vlm", "llm"],
             "capability_formats": fmts(["openai_responses", "openai_chat_completions"]),
             "default_api_formats": {"llm": "openai_responses", "vlm": "openai_responses"},
             "default_base_url": "https://api.x.ai/v1", "editable_base_url": False, "status": "supported"},
            {"id": "openai", "display_name": "OpenAI", "capabilities": ["asr", "vlm", "llm", "tts"],
             "capability_formats": {**fmts(["openai_responses", "openai_chat_completions"]), "asr": ["openai_audio_transcriptions"], "tts": ["openai_audio_speech"]},
             "default_api_formats": {"llm": "openai_responses", "vlm": "openai_responses", "asr": "openai_audio_transcriptions", "tts": "openai_audio_speech"},
             "default_base_url": "https://api.openai.com/v1", "editable_base_url": False, "status": "supported"},
            {"id": "anthropic", "display_name": "Anthropic (Claude)", "capabilities": ["vlm", "llm"],
             "capability_formats": fmts(["anthropic_messages"]), "default_api_formats": {"llm": "anthropic_messages", "vlm": "anthropic_messages"},
             "default_base_url": "https://api.anthropic.com/v1", "editable_base_url": False, "status": "supported"},
        ]
        for entry in self.ai_catalog:
            entry["route_options"] = self.ai_route_options.get(entry["id"], [])
        self.ai_system_prompt = ""
        self.ai_prompt_settings = {k: True for k in ("about_me", "background_model", "character", "conversation_rules",
                                                     "dialogue_state", "diary", "historical_visual", "history", "memory",
                                                     "music", "rendered_visual", "rolling_summary", "runtime", "tools")}
        self.ai_prompt_settings["system_prompt"] = False

    def _register_ai_routes(self) -> None:
        r = self.route
        r("GET", "/data/user/ai/backend", lambda rq: _ok({
            "active_state": "Busy" if self.conversation_active else "Idle", "architecture": self.ai_architecture,
            "backend": self.ai_backend, "can_switch_now": not self.conversation_active, "local_harness": "available",
            "local_harness_block_key": self._harness_block(), "local_harness_ready": not self._harness_block(), "switch_block_key": ""}))
        r("POST", "/data/user/ai/backend/switch", self._ai_switch_backend)
        r("POST", "/data/user/ai/architecture", self._ai_architecture)
        r("GET", "/data/user/ai/capability-routes", lambda rq: _ok(copy.deepcopy(list(self.ai_routes.values()))))
        r("PUT", "/data/user/ai/capability-routes/{capability}", self._ai_set_route)
        r("GET", "/data/user/ai/providers/catalog", lambda rq: _ok(copy.deepcopy(self.ai_catalog)))
        r("GET", "/data/user/ai/provider-profiles", lambda rq: _ok(copy.deepcopy(list(self.ai_profiles.values()))))
        r("POST", "/data/user/ai/provider-profiles", self._ai_create_profile)
        r("PUT", "/data/user/ai/provider-profiles/{id}", self._ai_update_profile)
        r("DELETE", "/data/user/ai/provider-profiles/{id}", self._ai_delete_profile)
        r("POST", "/data/user/ai/provider-profiles/{id}/test", self._ai_test_profile)
        r("GET", "/data/user/ai/provider-errors/latest", lambda rq: _ok(copy.deepcopy(self.ai_last_error)))
        r("GET", "/data/user/ai/system-prompt", lambda rq: _ok({"system_prompt": self.ai_system_prompt}))
        r("PUT", "/data/user/ai/system-prompt", self._ai_set_system_prompt)
        r("GET", "/data/user/ai/prompt-settings", lambda rq: _ok(copy.deepcopy(self.ai_prompt_settings)))
        r("PUT", "/data/user/ai/prompt-settings", self._ai_set_prompt_settings)

    def _harness_block(self) -> str:
        """Like the real device: the local brain isn't ready while a routed profile's credential isn't tested valid."""
        for route in self.ai_routes.values():
            profile = self.ai_profiles.get(route.get("profile_id") or "") if route.get("target_type") == "provider" else None
            if profile is not None and profile.get("credential_status") != "valid":
                return "AI_PROVIDER_CREDENTIAL_UNTESTED"
        return ""

    def _ai_busy(self) -> tuple[int, Any] | None:
        return (409, _error("CONVERSATION_ACTIVE", "A conversation is active", retryable=True)) if self.conversation_active else None

    def _ai_switch_backend(self, rq: SimRequest) -> tuple[int, Any]:
        backend = (rq.json or {}).get("backend")
        if backend not in ("cloud", "local_harness"):
            return 400, _error("INVALID_INPUT", "backend must be cloud or local_harness")
        if busy := self._ai_busy():
            return busy
        self.ai_backend = backend
        return _ok({"backend": backend})

    def _ai_architecture(self, rq: SimRequest) -> tuple[int, Any]:
        arch = (rq.json or {}).get("architecture")
        if arch not in ("chained", "live", "realtime"):
            return 400, _error("INVALID_INPUT", "unknown architecture")
        if busy := self._ai_busy():
            return busy
        self.ai_architecture = arch
        return _ok({"architecture": arch})

    AI_ROUTE_CAPABILITIES = ("realtime_conversation", "live_conversation", "asr", "vlm", "llm", "tts",
                             "live_backend", "live_llm", "pipeline_llm", "realtime_llm")

    def _ai_set_route(self, rq: SimRequest) -> tuple[int, Any]:
        cap = rq.params["capability"]
        if cap not in self.AI_ROUTE_CAPABILITIES:
            return 400, _error("AI_PROVIDER_INVALID_CAPABILITY", "unknown capability")
        if busy := self._ai_busy():
            return busy
        body = rq.json or {}
        if body.get("target_type") == "provider" and body.get("profile_id") not in self.ai_profiles:
            return 400, _error("INVALID_INPUT", "unknown provider profile")
        if body.get("target_type") == "conversation" and cap not in ("pipeline_llm", "realtime_llm", "live_llm"):
            return 400, _error("AI_PROVIDER_INVALID_BODY", "target_type conversation is only for maintenance routes")
        if "options_json" in body:
            try:
                if not isinstance(json.loads(body["options_json"] or "{}"), dict):
                    raise ValueError
            except ValueError:
                return 400, _error("AI_PROVIDER_INVALID_OPTIONS", "options_json must be a JSON object")
        route = self.ai_routes.setdefault(cap, {"capability": cap, "target_type": "company_cloud", "profile_id": "", "api_format": "",
                                                "model": "", "voice": "", "options_json": "{}"})
        # Fields left out keep their value (the safe assumption for the real device), including options.
        for f in ("target_type", "profile_id", "api_format", "model", "voice", "options_json"):
            if f in body:
                route[f] = body[f]
        if isinstance(body.get("options"), dict):  # options overrides options_json when supplied
            route["options_json"] = json.dumps(body["options"], separators=(",", ":"))
        route["updated_at"] = formatdate(self.clock(), usegmt=True)
        self.ai_route_writes.append((cap, copy.deepcopy(body)))
        return _ok(copy.deepcopy(route))

    def _ai_set_system_prompt(self, rq: SimRequest) -> tuple[int, Any]:
        self.ai_prompt_writes.append("system-prompt")
        self.ai_system_prompt = str((rq.json or {}).get("system_prompt") or "")
        return _ok({"system_prompt": self.ai_system_prompt})

    def _ai_set_prompt_settings(self, rq: SimRequest) -> tuple[int, Any]:
        self.ai_prompt_writes.append("prompt-settings")
        self.ai_prompt_settings.update({k: bool(v) for k, v in (rq.json or {}).items()})
        return _ok(copy.deepcopy(self.ai_prompt_settings))

    def _ai_profile_body(self, rq: SimRequest, profile: dict[str, Any]) -> None:
        body = rq.json or {}
        for f in ("display_name", "base_url", "capabilities", "enabled"):
            if f in body:
                profile[f] = body[f]
        if body.get("api_key"):
            self.ai_profile_keys[profile["id"]] = body["api_key"]
            profile["credential_status"] = "untested"
        profile["has_credential"] = profile["id"] in self.ai_profile_keys

    def _ai_create_profile(self, rq: SimRequest) -> tuple[int, Any]:
        provider = (rq.json or {}).get("provider_id")
        if provider not in {c["id"] for c in self.ai_catalog}:
            return 400, _error("INVALID_INPUT", "unknown provider_id")
        if busy := self._ai_busy():
            return busy
        pid = str(uuid.uuid4())
        profile = {"id": pid, "provider_id": provider, "display_name": "", "base_url": "", "capabilities": [], "enabled": True,
                   "credential_status": "missing", "has_credential": False}
        self.ai_profiles[pid] = profile
        self._ai_profile_body(rq, profile)
        return _ok(copy.deepcopy(profile))

    def _ai_update_profile(self, rq: SimRequest) -> tuple[int, Any]:
        profile = self.ai_profiles.get(rq.params["id"])
        if not profile:
            return 404, _error("NOT_FOUND", "profile not found")
        if busy := self._ai_busy():
            return busy
        self._ai_profile_body(rq, profile)
        return _ok(copy.deepcopy(profile))

    def _ai_delete_profile(self, rq: SimRequest) -> tuple[int, Any]:
        if rq.params["id"] not in self.ai_profiles:
            return 404, _error("NOT_FOUND", "profile not found")
        if busy := self._ai_busy():
            return busy
        self.ai_profiles.pop(rq.params["id"])
        self.ai_profile_keys.pop(rq.params["id"], None)
        return _ok({})

    def _ai_test_profile(self, rq: SimRequest) -> tuple[int, Any]:
        profile = self.ai_profiles.get(rq.params["id"])
        if not profile:
            return 404, _error("NOT_FOUND", "profile not found")
        url = profile.get("base_url") or ""
        if not profile.get("has_credential"):  # the real device refuses a profile without a key, even for Ollama
            return 400, _error("PROVIDER_CREDENTIAL_MISSING", "provider credential is missing")
        if any(h in url for h in self.unreachable_hosts):
            self.ai_last_error = {"source": "test", "provider_id": profile["provider_id"], "profile_id": profile["id"],
                                  "base_url": url, "code": "NETWORK_ERROR", "retryable": True,
                                  "message": f'Get "{url}/models": dial tcp: i/o timeout', "occurred_at_ms": int(self.clock() * 1000)}
            profile["credential_status"] = "unavailable"
            return 502, _error("PROVIDER_TEST_FAILED", "provider connectivity test failed", retryable=True)
        profile["credential_status"] = "valid"
        caps = {c: ("available" if c in ("llm", "vlm") else "unavailable") for c in ("asr", "llm", "tts", "vlm")}
        return _ok({"probe": {"status": "available", "models": list(self.provider_models), "capabilities": caps,
                              "provider_id": profile["provider_id"]}, "profile": copy.deepcopy(profile)})

    # screen, proactive, lights
    def _set_brightness(self, rq: SimRequest) -> tuple[int, Any]:
        level = (rq.json or {}).get("level")
        if not isinstance(level, int) or not 0 <= level <= 100:
            return 400, _error("INVALID_INPUT", "level must be 0-100")
        self.brightness["level"] = level
        return _ok(dict(self.brightness))

    def _set_screen(self, rq: SimRequest) -> tuple[int, Any]:
        on = (rq.json or {}).get("on")
        if not isinstance(on, bool):
            return 400, _error("INVALID_INPUT", "on must be boolean")
        self.screen_on = on
        return _ok({"on": on, "channels": [], "command_sent": True})

    def _set_proactive(self, rq: SimRequest) -> tuple[int, Any]:
        config = (rq.json or {}).get("config")
        if not isinstance(config, dict) or not {"enabled", "triggers", "inhibitors", "runtime"} <= set(config):
            return 400, _error("INVALID_INPUT", "PUT must contain the complete config")
        self.proactive = copy.deepcopy(config)
        return _ok({"config": copy.deepcopy(self.proactive)})

    def _set_lights(self, rq: SimRequest) -> tuple[int, Any]:
        self.lights.update({k: v for k, v in (rq.json or {}).items() if k in self.lights and isinstance(v, bool)})
        return _ok(dict(self.lights))

    def _apply_light(self, rq: SimRequest) -> tuple[int, Any]:
        pid = rq.params["projectId"]
        if not any(p["id"] == pid for p in self.light_projects):
            return 404, _error("NOT_FOUND", "Unknown light project")
        self.applied_light = {"projectId": pid, "sourceType": "project", "sourceId": pid}
        return _ok({"programId": pid, "entries": []})

    def _preview_light(self, rq: SimRequest) -> tuple[int, Any]:
        draft = (rq.json or {}).get("project")
        if isinstance(draft, dict):  # an unsaved draft, as the spec allows
            missing = [k for k in ("name", "version", "ledCount", "durationMs", "segments") if k not in draft]
            if missing:
                return 400, _error("INVALID_ARGUMENT", f"Draft is missing {', '.join(missing)}")
            self.light_preview = draft
            return _ok({"success": True})
        pid = (rq.json or {}).get("project_id")
        if not any(p["id"] == pid for p in self.light_projects):
            return 404, _error("NOT_FOUND", "Unknown light project")
        self.light_preview = pid
        return _ok({"success": True})

    def _stop_light(self, rq: SimRequest) -> tuple[int, Any]:
        self.light_preview = None
        return _ok({"success": True})

    # character and model
    def add_chat(self, role: str, content: str, *, slot: int | None = None, content_type: str = "text") -> str:
        """Add one chat history record (tests); returns its chat_id."""
        self.chat_seq += 1
        chat_id = f"chat_{self.chat_seq:06d}"
        self.chat.append({"chat_id": chat_id, "slot_number": slot or self.slot, "character_id": "char-sim", "group_chat_id": "",
                          "user_sso_id": "user-sim", "role": role, "content_type": content_type, "content": content,
                          "turn_id": f"turn_{self.chat_seq:06d}", "seq": 0, "metadata": "",
                          "created_at": f"2026-12-06T10:{self.chat_seq // 60 % 60:02d}:{self.chat_seq % 60:02d}Z",
                          "updated_at": ""})
        return chat_id

    def _chat_history(self, rq: SimRequest) -> tuple[int, Any]:
        try:
            slot = int(rq.query.get("slot", ""))
            limit = int(rq.query.get("limit", "50"))
        except ValueError:
            return 400, _error("INVALID_INPUT", "slot is required")
        if not 1 <= slot <= 5 or not 1 <= limit <= 100:
            return 400, _error("INVALID_INPUT", "slot 1-5, limit 1-100")
        records = [c for c in self.chat if c["slot_number"] == slot]
        end = int(rq.query["cursor"]) if rq.query.get("cursor") else len(records)  # newest first, paging into the past
        start = max(0, end - limit)
        return _ok({"items": copy.deepcopy(records[start:end]), "has_more": start > 0, "next_cursor": str(start) if start else ""})

    def _delete_chat_items(self, rq: SimRequest) -> tuple[int, Any]:
        b = rq.json or {}
        ids = b.get("chat_ids")
        if not isinstance(ids, list) or not 1 <= len(ids) <= 500 or not isinstance(b.get("slot_number"), int):
            return 400, _error("INVALID_INPUT", "chat_ids (1-500) and slot_number are required")
        if self.conversation_state != "Idle":
            return 409, _error("DEVICE_BUSY", "Device is busy", retryable=True)
        gone = [c["chat_id"] for c in self.chat if c["chat_id"] in ids and c["slot_number"] == b["slot_number"]]
        self.chat = [c for c in self.chat if c["chat_id"] not in gone]
        return 200, {"success": True, "local_success": True, "local_deleted": len(gone), "deleted_chat_ids": gone, "message": ""}

    def _set_slot(self, rq: SimRequest) -> tuple[int, Any]:
        slot = (rq.json or {}).get("slot_number")
        if not any(c["slot_number"] == slot for c in self.characters):
            return 400, _error("INVALID_INPUT", "Unknown slot")
        self.slot = slot
        self.loading_polls_remaining = self.model_polls_to_load
        self.load_error = False
        self._new_load_generation()
        return _ok({"message": "switching", "success": True})

    def _get_model(self, rq: SimRequest) -> tuple[int, Any]:
        if self.loading_polls_remaining > 0:
            self.loading_polls_remaining -= 1
            if self.loading_polls_remaining == 0:
                if self.fail_next_load:
                    self.load_error, self.fail_next_load = True, False
                self.events.emit("character_model", self.model_state())
        return _ok(self.model_state())

    def _apply_outfit(self, rq: SimRequest) -> tuple[int, Any]:
        payload = rq.json or {}
        missing = {"available_cloths", "link_other_original_cloth", "selected_cloth"} - set(payload)
        if missing:
            return 400, _error("INVALID_INPUT", f"Missing {sorted(missing)}")
        character = next((c for c in self.characters if c["slot_number"] == payload.get("slot_number", self.slot)), None)
        if character is None or str(payload["selected_cloth"]) not in character["available_cloths"].split(","):
            return 400, _error("INVALID_INPUT", "Unknown outfit")
        character["selected_cloth"] = payload["selected_cloth"]
        self._new_load_generation()
        return _ok(copy.deepcopy(character))

    def _check_generation(self, given: Any) -> tuple[int, Any] | None:
        if given != self.load_generation:
            return 409, _error("MODEL_CHANGED", "The model changed; re-read before retrying")
        return None

    def _model_control(self, rq: SimRequest) -> tuple[int, Any]:
        payload = rq.json or {}
        stale = self._check_generation(payload.get("load_generation"))
        if stale:
            return stale
        action, ref = payload.get("action"), payload.get("ref")
        morph = next((m for m in self.morphs if m["ref"] == ref), None) if ref else None
        if action in {"preview", "commit"}:
            if morph is None:
                return 400, _error("INVALID_INPUT", "Unknown morph ref")
            morph["value"] = float(payload.get("value", 0))
        elif action == "reset":
            if morph is None:
                return 400, _error("INVALID_INPUT", "Unknown morph ref")
            morph["value"] = 0.0
        elif action == "reset_all":
            for m in self.morphs:
                m["value"] = 0.0
        else:
            return 400, _error("INVALID_INPUT", "Unknown action")
        return _ok(self.model_state())

    # recording
    def _record_start(self, rq: SimRequest) -> tuple[int, Any]:
        if self.record_active:
            return 409, _error("RECORDING_ACTIVE", "Already recording")  # simulator's choice of code
        self.record_active, self.record_audio, self.record_session = True, None, uuid.uuid4().hex
        return _ok({"session_id": self.record_session, "active": True, "audio_format": "wav", "started_at_ms": int(self.clock() * 1000)})

    def _record_stop(self, rq: SimRequest) -> tuple[int, Any]:
        if self.record_active:
            self.record_active, self.record_audio = False, _SILENT_WAV
        data: dict[str, Any] = {"session_id": self.record_session, "active": False, "audio_format": "wav"}
        if self.record_audio is not None:
            data.update(audio_base64=base64.b64encode(self.record_audio).decode(), audio_bytes=len(self.record_audio), duration_ms=100)
            self.record_audio = None  # delivered once
        return _ok(data)

    # media
    def _list_media(self, rq: SimRequest) -> tuple[int, Any]:
        data = {"canvas": {"width": 800, "height": 1280, "unit": "px"}, "channels": {"visual": None, "audio": None},
                "sessions": [copy.deepcopy(s) for s in self.media.values()], "pending": None}
        if self.visual_unavailable_reason:
            data["visual_unavailable_reason"] = self.visual_unavailable_reason
        return _ok(data)

    def _create_media(self, rq: SimRequest) -> tuple[int, Any]:
        if "file" not in rq.form or "request" not in rq.form:
            return 400, _error("INVALID_INPUT", "Multipart body needs 'request' and 'file' parts")
        request = json.loads(rq.form["request"][1])
        ctype = rq.form["file"][0] or ""
        kind = ctype.split("/")[0] if ctype.split("/")[0] in {"audio", "image", "video"} else None
        if kind is None:
            return 415, _error("UNSUPPORTED_MEDIA_TYPE", f"Unsupported type {ctype}")
        if kind in ("image", "video") and not request.get("layout"):  # as the real device (fw 261125204)
            return 400, _error("INVALID_ARGUMENT", "layout is required for images and videos")
        if kind == "image" and "playback" in request:  # also as the real device
            return 400, _error("INVALID_ARGUMENT", "images do not accept playback")
        session_id = uuid.uuid4().hex
        self.media[session_id] = {
            "session_id": session_id, "request_id": request.get("request_id"), "kind": kind, "state": "active",
            "is_playing": True, "playback": request.get("playback"), "close_reason": None, "error": None,
            "_polls": 0, "_bytes": len(rq.form["file"][1]),
        }
        return 202, {"success": True, "data": self._public(self.media[session_id])}

    @staticmethod
    def _public(session: dict[str, Any]) -> dict[str, Any]:
        return {k: v for k, v in session.items() if not k.startswith("_")}

    def _get_media(self, rq: SimRequest) -> tuple[int, Any]:
        session = self.media.get(rq.params["session_id"])
        if session is None:
            return 404, _error("NOT_FOUND", "Unknown media session")
        if session["state"] == "active":
            session["_polls"] += 1
            if session["_polls"] >= self.media_polls_to_finish:
                if self.media_mode == "complete":
                    session.update(state="completed", is_playing=False)
                elif self.media_mode == "fail":
                    session.update(state="failed", is_playing=False, error={"code": "DECODE_FAILED", "message": "Simulated failure"})
                elif self.media_mode == "vanish":
                    del self.media[rq.params["session_id"]]
                    return 404, _error("NOT_FOUND", "Unknown media session")
        return _ok(self._public(session))

    def _close_media(self, rq: SimRequest) -> tuple[int, Any]:
        session = self.media.get(rq.params["session_id"])
        if session is None:
            return 404, _error("NOT_FOUND", "Unknown media session")
        if session["state"] == "active":
            session.update(state="closed", is_playing=False, close_reason="client_closed")  # simulator's choice of reason
        return _ok(self._public(session))

    def _media_action(self, rq: SimRequest) -> tuple[int, Any]:
        session = self.media.get(rq.params["session_id"])
        if session is None:
            return 404, _error("NOT_FOUND", "Unknown media session")
        action = (rq.json or {}).get("action")
        if action == "pause":
            session.update(state="paused", is_playing=False)
        elif action == "resume":
            session.update(state="active", is_playing=True)
        return _ok(self._public(session))

    # animation and expression
    def _animation_snapshot(self) -> dict[str, Any]:
        return {"version": 2, "slot_id": self.slot, "cloth_id": self.model_state()["cloth_number"],
                "load_generation": self.load_generation, "fingerprint": "sim-anim-fp", "ready": True, "compatible": True,
                "profile": {"version": 2, "revision": "0", "configured": False, "mode": "AUGMENT", "items": []}}

    def _animation_library(self) -> dict[str, Any]:
        return {"entries": copy.deepcopy(self.animation_entries), "snapshot": self._animation_snapshot(),
                "available": [{k: e[k] for k in ("source_id", "kind", "animation_id", "name")} for e in self.animation_entries],
                "user_generation": self.user_generation, "saved": False, "applied": True}

    def _check_identity(self, payload: dict[str, Any], fingerprint: str, revision: str) -> tuple[int, Any] | None:
        stale = self._check_generation(payload.get("load_generation"))
        if stale:
            return stale
        if payload.get("fingerprint") != fingerprint or str(payload.get("revision")) != revision \
                or str(payload.get("expected_user_generation")) != self.user_generation:
            return 409, _error("REVISION_CONFLICT", "Snapshot identity is out of date")  # simulator's choice of code
        return None

    def _animation_post(self, rq: SimRequest) -> tuple[int, Any]:
        payload = rq.json or {}
        action = payload.get("action")
        if action == "query":
            return _ok(self._animation_library())
        rejected = self._check_identity(payload, "sim-anim-fp", "0")
        if rejected:
            return rejected
        item = payload.get("item") or {}
        entry = next((e for e in self.animation_entries if e["animation_id"] == item.get("animation_id")), None)
        if entry is None:
            return 400, _error("INVALID_INPUT", "Unknown animation")
        if action == "preview":
            self.animation_previews.append(entry["animation_id"])
        elif action == "preference":
            entry["preference"].update(payload.get("preference") or {})
        return _ok(self._animation_library())

    def _expression_state(self) -> dict[str, Any]:
        return {"ready": True, "user_generation": self.user_generation, "saved": False, "applied": True, "snapshot": {
            "version": 1, "slot_id": self.slot, "cloth_id": self.model_state()["cloth_number"],
            "load_generation": self.load_generation, "fingerprint": "sim-expr-fp", "revision": "0",
            "preview_owner": self.expression_owner, "channels": copy.deepcopy(self.expression_channels),
            "profile": {"version": 1, "fingerprint": "sim-expr-fp", "revision": "0", "overrides": {}},
        }}

    def _expression_post(self, rq: SimRequest) -> tuple[int, Any]:
        payload = rq.json or {}
        action = payload.get("action")
        if action == "query":
            return _ok(self._expression_state())
        rejected = self._check_identity(payload, "sim-expr-fp", "0")
        if rejected:
            return rejected
        owner = payload.get("owner") or ""
        if action in {"test", "preview"}:
            if self.expression_owner and self.expression_owner != owner:
                return 409, _error("PREVIEW_OWNED", "Another editor owns the preview")  # simulator's choice of code
            self.expression_owner = owner
            if action == "test":
                self.expression_tests.append(payload.get("test_key", ""))
        elif action in {"heartbeat", "cancel"}:
            if self.expression_owner != owner:
                return 409, _error("PREVIEW_OWNED", "Not the preview owner")
            if action == "cancel":
                self.expression_owner = ""
        return _ok(self._expression_state())


# ----- events WebSocket -------------------------------------------------------

_CLOSED = object()


class FakeWebSocket:
    """The client side of a simulated events connection."""

    def __init__(self, hub: "FakeEventHub") -> None:
        self._hub = hub
        self._outgoing: asyncio.Queue[Any] = asyncio.Queue()
        self.topics: set[str] = set()
        self.closed = False

    def _push(self, message: Any) -> None:
        if not self.closed:
            self._outgoing.put_nowait(message)

    def _drop(self) -> None:
        self._outgoing.put_nowait(_CLOSED)
        self.closed = True

    async def send(self, raw: str) -> None:
        if self.closed:
            raise ConnectionResetError("Simulated connection closed")
        message = json.loads(raw)
        if message.get("type") == "subscribe":
            names = list(dict.fromkeys(message.get("data", {}).get("events", [])))
            unknown = [n for n in names if n not in self._hub.TOPICS]
            if unknown:
                self._push({"type": "result", "request_id": message.get("request_id"), "success": False,
                            "code": "INVALID_INPUT", "message": f"Unknown events: {unknown}"})
                return
            new = [n for n in names if n not in self.topics]
            self.topics = set(names)
            self._push({"type": "result", "request_id": message.get("request_id"), "success": True, "data": {"events": names}})
            # As on a real device: the current state of each newly subscribed topic follows the result.
            for topic in new:
                state = self._hub.device.topic_state(topic)
                if state is not None:
                    self._push({"type": topic, "data": state})

    async def recv(self) -> str:
        item = await self._outgoing.get()
        if item is _CLOSED:
            raise ConnectionResetError("Simulated connection dropped")
        return json.dumps(item)

    async def close(self) -> None:
        self.closed = True
        self._hub.sockets.discard(self)


@dataclass
class FakeEventHub:
    """Simulated ``/v1/ws/events`` (envelope ``{"type": topic, "data": ...}``, as on a real device)."""

    device: FakeDevice
    sockets: set[FakeWebSocket] = field(default_factory=set)
    connect_count: int = 0

    TOPICS = frozenset({
        "bluetooth_state", "character_model", "chat_history", "chat_turn", "music_audio_route",
        "music_page", "music_playback", "music_source", "music_storage", "music_track_ended",
    })

    async def connect(self, url: str) -> FakeWebSocket:
        """Connect factory for :class:`open27.transport.events.EventStream`."""
        self.connect_count += 1
        device = self.device
        if device.offline:
            raise ConnectionRefusedError("Simulated device offline")
        parts = urlsplit(url)
        query = dict(parse_qsl(parts.query))
        names = device.profile.ws_params
        fields = {
            "signature": query.get(names["sig"]),
            "timestamp": query.get(names["timestamp"]),
            "nonce": query.get(names["nonce"]),
            "payload_mode": query.get(names["payload_mode"]),
            "body_sha256": query.get(names["body_hash"]),
            "user_id": query.get(names["user_id"]),
        }
        rejected = device._verify("GET", parts.path, fields, query.get(names["session_id"], ""),
                                  body=b"", expected_mode=device.profile.payload_empty)
        if rejected:
            raise FakeHandshakeRejected(rejected[0], rejected[1]["code"])
        socket = FakeWebSocket(self)
        self.sockets.add(socket)
        socket._push({"type": "ready", "data": {"protocol_version": "v1"}})
        return socket

    def emit(self, topic: str, data: Any) -> int:
        """Send an event to every connection subscribed to ``topic``. Returns how many received it."""
        delivered = 0
        for socket in list(self.sockets):
            if topic in socket.topics and not socket.closed:
                socket._push({"type": topic, "data": data})
                delivered += 1
        return delivered

    def drop_all(self) -> None:
        """Drop every open connection, as if the network blipped."""
        for socket in list(self.sockets):
            socket._drop()
        self.sockets.clear()

class FakePairingApp:
    """An app on this computer that follows the pairing contract (HOST_CONTRACT: Pairing with your own app).

    Use ``transport`` as the host's ``app_transport``. ``answer`` decides what the app's user does with a
    request: ``"approve"``, ``"deny"``, ``"expire"`` or ``None`` (leave it pending). ``shape`` breaks one
    reply on purpose: ``"discovery"``, ``"version"``, ``"redirect"`` or ``"base_url"``.
    """

    def __init__(self, *, answer: str | None = "approve", shape: str | None = None, name: str = "Fixture App",
                 base_url: str = "http://127.0.0.1:8000/relay/v1", expires_in_s: float = 30, has_pairing: bool = True) -> None:
        self.answer, self.shape, self.name, self.base_url = answer, shape, name, base_url
        self.expires_in_s, self.has_pairing = expires_in_s, has_pairing
        self.requests: dict[str, dict[str, Any]] = {}
        self.received: list[dict[str, Any]] = []   # request bodies, as the app saw them
        self.issued: list[str] = []                # keys handed out by collect
        self.collects = 0
        self.cancelled: list[str] = []
        self.transport = httpx.MockTransport(self.handle)

    @staticmethod
    def _reply(status: int, body: Any) -> httpx.Response:
        return httpx.Response(status, json=body)

    def _refuse(self, status: int, code: str, message: str) -> httpx.Response:
        return self._reply(status, {"error": {"code": code, "message": message}})

    def handle(self, request: httpx.Request) -> httpx.Response:
        path, method = request.url.path, request.method
        if path == "/.well-known/open27-pairing" and method == "GET":
            if not self.has_pairing:
                return httpx.Response(404, text="Not found")
            if self.shape == "redirect":
                return httpx.Response(302, headers={"location": "http://example.com/"})
            if self.shape == "discovery":
                return self._reply(200, {"hello": "world"})
            version = 2 if self.shape == "version" else 1
            return self._reply(200, {"open27_pairing": version, "app_name": self.name, "requests": "/pair/v1/requests"})
        if path == "/pair/v1/requests" and method == "POST":
            body = json.loads(request.content or b"{}")
            self.received.append(body)
            if any(r["state"] == "pending" for r in self.requests.values()):
                return self._refuse(409, "busy", "Another pairing request is waiting for approval")
            request_id = secrets.token_urlsafe(16)
            state = {"approve": "approved", "deny": "denied", "expire": "expired"}.get(self.answer or "", "pending")
            self.requests[request_id] = {"state": state, "verifier": body.get("verifier"), "collected": False,
                                         "body": body}
            return self._reply(202, {"request_id": request_id, "expires_in_s": self.expires_in_s, "poll_after_s": 0})
        match = re.fullmatch(r"/pair/v1/requests/([^/]+)(/collect)?", path)
        if not match or match.group(1) not in self.requests:
            return self._refuse(404, "not_found", "No such pairing request")
        entry = self.requests[match.group(1)]
        if method == "GET" and not match.group(2):
            reply = {"state": entry["state"]}
            if entry["state"] == "denied":
                reply["reason"] = "The user said no"
            return self._reply(200, reply)
        body = json.loads(request.content or b"{}")
        if method == "DELETE" and not match.group(2):
            if body.get("verifier") != entry["verifier"]:
                return self._refuse(403, "verifier", "That isn't the requester's verifier")
            entry["state"] = "cancelled"
            self.cancelled.append(match.group(1))
            return self._reply(200, {"cancelled": True})
        if method == "POST" and match.group(2):
            self.collects += 1
            if body.get("verifier") != entry["verifier"]:
                entry["state"] = "ended"
                return self._refuse(403, "verifier", "That isn't the requester's verifier")
            if entry["state"] != "approved" or entry["collected"]:
                return self._refuse(410, "gone", "This pairing was already collected or has ended")
            entry["collected"] = True
            key = secrets.token_hex(32)
            self.issued.append(key)
            base_url = "http://203.0.113.5:8000/relay/v1" if self.shape == "base_url" else self.base_url
            return self._reply(200, {"key": key, "base_url": base_url, "service_name": self.name})
        return self._refuse(405, "method", "Not allowed")
