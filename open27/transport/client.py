# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
#
# Copyright (c) 2026 Square Beret

"""Signed async HTTP client for the Local Network API.

Rules (see Documentation/HOST_CONTRACT.md):

* every request is freshly signed (new timestamp and nonce), including retries;
* writes are never retried automatically; reads are retried once on a network error;
* every call carries a correlation ID, generated if the caller doesn't supply one;
* HTTP 202 is reported as ``accepted``. Neither 200 nor 202 proves playback or
  rendering finished;
* the client remembers when the device last answered, so a host can ping only
  after a quiet period.
"""

from __future__ import annotations

import json as jsonlib
import time
import uuid
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from typing import Any, Callable, Mapping
from urllib.parse import urlencode

import httpx

from ..credentials import DeviceCredentials
from . import errors, signing
from .signing import DEFAULT_PROFILE, SigningProfile

API_PREFIX = "/v1/api"
DEFAULT_PORT = 8081  # observed on a real device (2026-11-28); the specification doesn't state it
_READ_METHODS = {"GET", "HEAD"}


@dataclass
class Result:
    """A successful response."""

    status_code: int
    data: Any
    correlation_id: str
    payload: Any

    @property
    def accepted(self) -> bool:
        """True for HTTP 202: the device took the request but hasn't finished it."""
        return self.status_code == 202


class DeviceClient:
    """Talks to one device. Use as an async context manager or call :meth:`aclose`."""

    def __init__(
        self,
        host: str,
        port: int = DEFAULT_PORT,
        *,
        credentials: DeviceCredentials | None = None,
        scheme: str = "http",
        timeout: float = 10.0,
        transport: httpx.AsyncBaseTransport | None = None,
        profile: SigningProfile = DEFAULT_PROFILE,
        quiet_after: float = 20.0,
        read_retries: int = 1,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.host = host
        self.port = port
        self.scheme = scheme
        self.credentials = credentials
        self.profile = profile
        self.quiet_after = quiet_after
        self.read_retries = read_retries
        self.clock = clock
        self.last_seen: float | None = None
        self.observer: Callable[..., None] | None = None
        self._http = httpx.AsyncClient(base_url=f"{scheme}://{host}:{port}", timeout=timeout, transport=transport)

    @classmethod
    def from_credentials(cls, credentials: DeviceCredentials, **kwargs: Any) -> "DeviceClient":
        return cls(credentials.host, credentials.port, credentials=credentials, **kwargs)

    async def __aenter__(self) -> "DeviceClient":
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._http.aclose()

    # ----- convenience ---------------------------------------------------
    async def get(self, path: str, **kwargs: Any) -> Result:
        return await self.request("GET", path, **kwargs)

    async def post(self, path: str, **kwargs: Any) -> Result:
        return await self.request("POST", path, **kwargs)

    async def put(self, path: str, **kwargs: Any) -> Result:
        return await self.request("PUT", path, **kwargs)

    async def patch(self, path: str, **kwargs: Any) -> Result:
        return await self.request("PATCH", path, **kwargs)

    async def delete(self, path: str, **kwargs: Any) -> Result:
        return await self.request("DELETE", path, **kwargs)

    # ----- chat history (CR25) ------------------------------------------
    async def current_slot(self) -> int:
        """The character slot CODIE is using now."""
        return int((await self.get("/data/user/slot")).data["slot_number"])

    async def chat_history_page(self, slot: int, *, limit: int = 100, cursor: str | None = None) -> dict[str, Any]:
        """One page of a slot's chat history, newest turns first page by page (records within a page oldest first):
        ``{"items": [...], "has_more": bool, "next_cursor": str}``. ``limit`` counts turns (at most 100)."""
        params: dict[str, Any] = {"slot": slot, "limit": limit}
        if cursor:
            params["cursor"] = cursor
        return (await self.get("/data/user/chat/history", params=params)).data or {}

    async def delete_chat_items(self, slot: int, chat_ids: list[str]) -> dict[str, Any]:
        """Delete chosen chat records of one slot (at most 500). CODIE also updates its running conversation context."""
        return (await self.delete("/data/user/chat/history/items", json={"chat_ids": list(chat_ids), "slot_number": slot})).payload or {}

    async def ping(self, *, correlation_id: str | None = None) -> Result:
        """Unsigned ``GET /auth/ping``: confirms the device's HTTP service is up."""
        return await self.request("GET", "/auth/ping", signed=False, correlation_id=correlation_id)

    def needs_ping(self) -> bool:
        """True when the device hasn't answered for longer than ``quiet_after`` seconds."""
        return self.last_seen is None or self.clock() - self.last_seen > self.quiet_after

    async def keepalive(self) -> bool:
        """Ping only if the connection has been quiet. Returns True if a ping was sent."""
        if not self.needs_ping():
            return False
        await self.ping()
        return True

    # ----- core ----------------------------------------------------------
    def observe(self, fields: dict[str, Any], payload: Any = None) -> None:
        if self.observer is not None:
            try:
                self.observer(fields, payload)
            except Exception:
                pass  # diagnostics must never change device communication

    def _sign(self, method: str, full_path: str, body: bytes, payload_mode: str) -> dict[str, str]:
        creds = self.credentials
        if creds is None:
            raise errors.Unauthorized("Not paired: no credentials for this device")
        if creds.session_expired(self.clock()):
            raise errors.Unauthorized("Pairing session expired; pair again", code="LOCAL_SESSION_EXPIRED")
        literal = self.profile.multipart_body_hash if payload_mode == self.profile.payload_multipart else None
        parts = signing.sign(creds.local_secret, creds.user_id, method, full_path,
                             body=body, payload_mode=payload_mode, now=self.clock(), body_sha256=literal)
        return signing.signed_headers(parts, creds.user_id, creds.local_session_id)

    def ws_url(self, path: str) -> str:
        """A freshly signed WebSocket URL for ``path`` (e.g. ``/v1/ws/events``)."""
        creds = self.credentials
        if creds is None:
            raise errors.Unauthorized("Not paired: no credentials for this device")
        parts = signing.sign(creds.local_secret, creds.user_id, "GET", path,
                             body=b"", payload_mode=self.profile.payload_empty, now=self.clock())
        query = signing.signed_query(parts, creds.user_id, creds.local_session_id, self.profile)
        scheme = "wss" if self.scheme == "https" else "ws"
        return f"{scheme}://{self.host}:{self.port}{path}?{urlencode(query)}"

    async def request(
        self,
        method: str,
        path: str,
        *,
        json: Any = None,
        content: bytes | None = None,
        content_type: str | None = None,
        payload_mode: str | None = None,
        params: Mapping[str, Any] | None = None,
        correlation_id: str | None = None,
        signed: bool = True,
        timeout: float | None = None,
    ) -> Result:
        """Send one request to ``/v1/api`` + ``path`` and return its result or raise a typed error.

        ``timeout`` overrides the client's default for this call (e.g. a long-running preview).
        """
        method = method.upper()
        correlation_id = correlation_id or uuid.uuid4().hex
        full_path = API_PREFIX + (path if path.startswith("/") else "/" + path)

        headers: dict[str, str] = {}
        if json is not None:
            body = jsonlib.dumps(json, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
            mode = payload_mode or self.profile.payload_json
        elif content:
            body = content
            if content_type:
                headers["Content-Type"] = content_type
            if not payload_mode:
                raise ValueError("payload_mode is required for non-JSON bodies")
            mode = payload_mode
        else:
            body = b""
            mode = payload_mode or self.profile.payload_empty

        attempts = 1 + (self.read_retries if method in _READ_METHODS else 0)
        for attempt in range(attempts):
            send_headers = dict(headers)
            if signed:
                send_headers.update(self._sign(method, full_path, body, mode))
            started = time.monotonic()
            operation_id = uuid.uuid4().hex
            observed = {"kind": "http", "transport": "http", "method": method, "endpoint": full_path,
                        "correlation_id": correlation_id, "operation_id": operation_id, "attempt": attempt + 1,
                        "origin": "Open27", "destination": f"{self.scheme}://{self.host}:{self.port}"}
            # Configuration/pairing bodies can contain credentials; never preview them.
            can_preview = "/chat/" in path or "/conversation/" in path
            self.observe({**observed, "phase": "send", "bytes": len(body)}, json if can_preview else None)
            try:
                extra = {"timeout": timeout} if timeout is not None else {}
                response = await self._http.request(method, full_path, content=body or None,
                                                    headers=send_headers, params=params, **extra)
            except httpx.TimeoutException as exc:
                self.observe({**observed, "phase": "error", "status": "timeout" if method in _READ_METHODS else "unknown",
                              "duration_ms": round((time.monotonic() - started) * 1000), "error_type": type(exc).__name__})
                if attempt + 1 < attempts:
                    continue
                outcome = "" if method in _READ_METHODS else " The outcome is unknown and the request was not retried."
                raise errors.RequestTimeout(f"No response from the device in time.{outcome}",
                                            correlation_id=correlation_id) from exc
            except httpx.TransportError as exc:
                self.observe({**observed, "phase": "error", "status": "unreachable" if method in _READ_METHODS else "unknown",
                              "duration_ms": round((time.monotonic() - started) * 1000), "error_type": type(exc).__name__})
                if attempt + 1 < attempts:
                    continue
                raise errors.DeviceOffline(f"Could not reach the device at {self.host}:{self.port}",
                                           correlation_id=correlation_id) from exc
            try:
                result = self._handle_response(response, correlation_id)
            except errors.Open27Error as exc:
                self.observe({**observed, "phase": "error", "status_code": response.status_code,
                              "status": "failed", "error_type": type(exc).__name__,
                              "duration_ms": round((time.monotonic() - started) * 1000)})
                raise
            self.observe({**observed, "phase": "receive", "origin": observed["destination"], "destination": "Open27",
                          "status_code": response.status_code, "status": "accepted" if result.accepted else "responded",
                          "bytes": len(response.content), "duration_ms": round((time.monotonic() - started) * 1000)},
                         result.payload if can_preview else None)
            return result
        raise AssertionError("unreachable")

    def _handle_response(self, response: httpx.Response, correlation_id: str) -> Result:
        self.last_seen = self.clock()
        try:
            payload = response.json()
        except ValueError:
            payload = response.text or None
        failed = response.status_code >= 400 or (isinstance(payload, dict) and payload.get("success") is False)
        if failed:
            error = errors.from_response(response.status_code, payload, correlation_id=correlation_id)
            if error.code == "REQUEST_EXPIRED":
                error = self._clock_skew(response, error)
            raise error
        data = payload.get("data") if isinstance(payload, dict) and "data" in payload else payload
        return Result(response.status_code, data, correlation_id, payload)

    def _clock_skew(self, response: httpx.Response, error: errors.Open27Error) -> errors.Open27Error:
        date = response.headers.get("Date")
        if not date:
            return error
        try:
            offset = parsedate_to_datetime(date).timestamp() - self.clock()
        except (TypeError, ValueError):
            return error
        if abs(offset) <= signing.MAX_SKEW_SECONDS:
            return error
        return errors.ClockSkew(
            f"This computer's clock is {offset:+.0f} s off from the device's; "
            f"requests must be within {signing.MAX_SKEW_SECONDS} s. Fix the system time.",
            code=error.code, status=error.status, correlation_id=error.correlation_id, offset_seconds=offset,
        )
