# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
#
# Copyright (c) 2026 Square Beret

"""Pairing with the host's own app (HOST_CONTRACT: "Pairing with your own app").

Open27 asks an app on this computer to pair, the app's user approves it in the
app, and the app issues the key. Open27 then collects the key once and saves the
app as a relayed service. Open27 knows no app by name.

Safety rules kept here:

* only addresses on this computer, over http or https;
* no redirects, no proxies from the environment, 5 s per reply, 64 KiB per reply;
* the collected key goes straight into the service store: it is never returned,
  published or logged, and neither is the verifier.
"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import json
import logging
import re
import secrets
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable
from urllib.parse import quote, urlsplit

from ..provider.harness import LOCAL_SERVER
from ..provider.services import ServiceStore
from ..transport import errors

PAIRING_VERSION = 1
WELL_KNOWN = "/.well-known/open27-pairing"
TIMEOUT_S = 5.0
MAX_BYTES = 64 * 1024
MAX_EXPIRY_S = 300
KEEP_FINISHED_S = 600
FINISHED = ("saved", "denied", "expired", "failed", "cancelled")
_LOOPBACK_NAMES = {"localhost"}
_REQUEST_ID = re.compile(r"^[A-Za-z0-9._~-]{8,200}$")
log = logging.getLogger("open27.pairing")


class AppError(Exception):
    """The app answered with an error reply; ``message`` is the app's own sentence for the user."""

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


def _is_loopback(host: str) -> bool:
    if host.lower() in _LOOPBACK_NAMES:
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def origin_of(address: str) -> str | None:
    """``scheme://host:port`` of an address, with ``localhost`` written as ``127.0.0.1``; None if it has no host."""
    text = (address or "").strip()
    parts = urlsplit(text if "//" in text else "http://" + text)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return None
    try:
        port = parts.port or (443 if parts.scheme == "https" else 80)
    except ValueError:
        return None
    host = "127.0.0.1" if parts.hostname.lower() == "localhost" else parts.hostname
    if ":" in host:
        host = f"[{host}]"
    return f"{parts.scheme}://{host}:{port}"


def local_origin(address: str, what: str = "Pairing") -> str:
    """The origin of an address on this computer, or an error saying pairing is for apps on this computer."""
    origin = origin_of(address)
    host = urlsplit(origin).hostname if origin else None
    if not origin or not host or not _is_loopback(host):
        raise errors.InvalidRequest(f"{what} works only with an app on this computer (an address such as "
                                    "http://127.0.0.1:8000). Set up an app elsewhere by hand.")
    return origin


def find_app_service(services: ServiceStore, origin: str) -> dict[str, Any] | None:
    """The saved app service at the same address (scheme, host and port), if there is one."""
    for service in services.list():
        if service.get("is_app") and service.get("base_url") and origin_of(service["base_url"]) == origin:
            return service
    return None


def _text(value: Any, limit: int) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() and len(value) <= limit else None


class AppClient:
    """JSON over HTTP to an app on this computer, within the contract's limits."""

    def __init__(self, transport: Any = None, timeout: float = TIMEOUT_S) -> None:
        self.transport, self.timeout = transport, timeout

    async def call(self, method: str, url: str, body: dict[str, Any] | None = None) -> tuple[int, dict[str, Any]]:
        import httpx

        try:
            async with httpx.AsyncClient(transport=self.transport, timeout=self.timeout, follow_redirects=False,
                                         trust_env=False) as client:
                async with client.stream(method, url, json=body) as response:
                    raw = b""
                    async for chunk in response.aiter_bytes():
                        raw += chunk
                        if len(raw) > MAX_BYTES:
                            raise errors.InvalidRequest("The app's reply was too large")
                    status = response.status_code
        except httpx.TimeoutException:
            raise errors.RequestTimeout("The app didn't answer in time") from None
        except httpx.HTTPError:
            raise errors.DeviceOffline("The app isn't answering at that address. Is it running?") from None
        if 300 <= status < 400:
            raise errors.InvalidRequest("The app answered with a redirect, which Open27 doesn't follow when pairing")
        try:
            data = json.loads(raw.decode("utf-8")) if raw else {}
        except (UnicodeDecodeError, ValueError):
            data = None
        if status >= 400:
            error = data.get("error") if isinstance(data, dict) else None
            message = _text(error.get("message"), 500) if isinstance(error, dict) else None
            code = _text(error.get("code"), 100) if isinstance(error, dict) else None
            raise AppError(status, code or "error", message or f"The app refused (HTTP {status})")
        if not isinstance(data, dict):
            raise errors.InvalidRequest("The app's reply wasn't the JSON object the pairing contract describes")
        return status, data


@dataclass
class AppPairing:
    id: str
    origin: str
    requests_url: str
    device_id: str
    app_name: str
    code: str
    verifier: str = field(repr=False)
    request_id: str = ""
    replaces: str | None = None
    expires_at: float = 0.0
    poll_after_s: float = 1.0
    state: str = "pending"
    reason: str | None = None
    service_id: str | None = None
    finished_at: float | None = None
    task: asyncio.Task[None] | None = field(default=None, repr=False)

    def public(self, *, with_code: bool = True) -> dict[str, Any]:
        out: dict[str, Any] = {"pairing_id": self.id, "state": self.state, "reason": self.reason,
                               "service_id": self.service_id, "app_name": self.app_name, "replaces": self.replaces,
                               "device_id": self.device_id}
        if self.state == "pending":
            out["expires_in_s"] = max(0, round(self.expires_at - time.monotonic()))
            if with_code:
                out["code"] = self.code
        return out


class AppPairings:
    """Pairings in progress. ``publish`` gets ``pairing.changed`` events; ``on_saved(service_id)`` runs after a save."""

    def __init__(self, services: ServiceStore, publish: Callable[[dict[str, Any]], None], *,
                 transport: Any = None, on_saved: Callable[[str], Any] | None = None, min_poll_s: float = 0.5) -> None:
        self.services, self.publish, self.on_saved = services, publish, on_saved
        self.client = AppClient(transport)
        self.min_poll_s = min_poll_s
        self.items: dict[str, AppPairing] = {}

    # ----- the contract's discovery -----
    async def discover(self, address: str) -> tuple[str, str, str]:
        """(origin, app name, requests URL) for an app that offers pairing contract version 1."""
        origin = local_origin(address)
        try:
            _, data = await self.client.call("GET", origin + WELL_KNOWN)
        except AppError as exc:
            if exc.status == 404:
                raise errors.Unsupported("The app at that address doesn't offer pairing. Set it up by hand instead.") from None
            raise errors.Conflict(exc.message) from None
        version, name, path = data.get("open27_pairing"), _text(data.get("app_name"), 80), data.get("requests")
        if version != PAIRING_VERSION or isinstance(version, bool):
            raise errors.Unsupported("The app offers a pairing version this Open27 doesn't know" if isinstance(version, int)
                                     else "The app at that address doesn't offer pairing. Set it up by hand instead.")
        if not name or not isinstance(path, str) or not path.startswith("/") or path.startswith("//") \
                or len(path) > 200 or any(c in path for c in "?#\\ \r\n"):
            raise errors.Unsupported("The app's pairing reply isn't in the contract's shape")
        return origin, name, origin + path.rstrip("/")

    async def check(self, address: str) -> dict[str, Any]:
        try:
            origin, name, _ = await self.discover(address)
        except (errors.Unsupported, errors.InvalidRequest, errors.DeviceOffline, errors.RequestTimeout, errors.Conflict) as exc:
            return {"supported": False, "reason": str(exc), "app_name": None, "replaces": None}
        existing = find_app_service(self.services, origin)
        return {"supported": True, "app_name": name, "replaces": existing["id"] if existing else None,
                "replaces_name": existing["name"] if existing else None}

    # ----- one pairing -----
    async def start(self, address: str, device_id: str, device_name: str, host_version: str) -> dict[str, Any]:
        self._prune()
        origin, name, requests_url = await self.discover(address)
        existing = find_app_service(self.services, origin)
        pairing = AppPairing(id=uuid.uuid4().hex[:12], origin=origin, requests_url=requests_url, device_id=device_id,
                             app_name=name, code=f"{secrets.randbelow(10 ** 6):06d}", verifier=secrets.token_urlsafe(32),
                             replaces=existing["id"] if existing else None)
        body = {"device_id": device_id, "device_name": device_name, "code": pairing.code, "verifier": pairing.verifier,
                "host": {"name": "Open27", "version": host_version}}
        try:
            _, reply = await self.client.call("POST", requests_url, body)
        except AppError as exc:
            raise errors.Conflict(exc.message) from None
        request_id, expires, poll = reply.get("request_id"), reply.get("expires_in_s"), reply.get("poll_after_s", 1)
        if not isinstance(request_id, str) or not _REQUEST_ID.match(request_id) \
                or not isinstance(expires, (int, float)) or isinstance(expires, bool) or expires <= 0 \
                or not isinstance(poll, (int, float)) or isinstance(poll, bool):
            raise errors.Unsupported("The app's pairing reply isn't in the contract's shape")
        pairing.request_id = request_id
        pairing.expires_at = time.monotonic() + min(float(expires), MAX_EXPIRY_S)
        pairing.poll_after_s = min(max(float(poll), self.min_poll_s), 10.0)
        self.items[pairing.id] = pairing
        self._announce(pairing)
        pairing.task = asyncio.create_task(self._follow(pairing))
        return pairing.public()

    def status(self, pairing_id: str) -> dict[str, Any]:
        pairing = self.items.get(pairing_id)
        if pairing is None:
            raise errors.Unsupported(f"No pairing {pairing_id}")
        return pairing.public()

    async def cancel(self, pairing_id: str) -> dict[str, Any]:
        pairing = self.items.get(pairing_id)
        if pairing is None:
            raise errors.Unsupported(f"No pairing {pairing_id}")
        if pairing.state == "pending":
            if pairing.task:
                pairing.task.cancel()
            await self._cancel_at_app(pairing)
            self._finish(pairing, "cancelled", None)
        return pairing.public()

    async def close(self) -> None:
        for pairing in list(self.items.values()):
            if pairing.state == "pending":
                if pairing.task:
                    pairing.task.cancel()
                await self._cancel_at_app(pairing)

    # ----- internals -----
    def _url(self, pairing: AppPairing, suffix: str = "") -> str:
        return f"{pairing.requests_url}/{quote(pairing.request_id, safe='')}{suffix}"

    async def _follow(self, pairing: AppPairing) -> None:
        try:
            while pairing.state == "pending":
                await asyncio.sleep(pairing.poll_after_s)
                if time.monotonic() >= pairing.expires_at:
                    await self._cancel_at_app(pairing)
                    self._finish(pairing, "expired", "Nobody approved the pairing in time")
                    return
                try:
                    _, reply = await self.client.call("GET", self._url(pairing))
                except AppError as exc:
                    self._finish(pairing, "expired" if exc.status in (404, 410) else "failed", exc.message)
                    return
                state, reason = reply.get("state"), _text(reply.get("reason"), 300)
                if state == "pending":
                    continue
                if state == "approved":
                    await self._collect(pairing)
                elif state == "denied":
                    self._finish(pairing, "denied", reason or f"{pairing.app_name} turned the pairing down")
                elif state == "expired":
                    self._finish(pairing, "expired", reason or "The pairing request ran out of time")
                else:
                    self._finish(pairing, "failed", "The app's pairing reply isn't in the contract's shape")
        except asyncio.CancelledError:
            raise
        except errors.Open27Error as exc:
            self._finish(pairing, "failed", str(exc))
        except Exception:  # never let a background pairing die silently
            log.exception("pairing %s failed", pairing.id)
            self._finish(pairing, "failed", "Pairing stopped because of an unexpected problem")

    async def _collect(self, pairing: AppPairing) -> None:
        try:
            _, reply = await self.client.call("POST", self._url(pairing, "/collect"), {"verifier": pairing.verifier})
        except AppError as exc:
            self._finish(pairing, "failed", exc.message)
            return
        key, base_url = reply.get("key"), reply.get("base_url")
        if not isinstance(key, str) or not key or len(key) > 4096 or any(c.isspace() for c in key) \
                or not isinstance(base_url, str):
            self._finish(pairing, "failed", "The app's pairing reply isn't in the contract's shape")
            return
        try:
            local_origin(base_url, "CODIE's address for the app")
        except errors.InvalidRequest:
            self._finish(pairing, "failed", "The app gave an address that isn't on this computer, so it wasn't saved")
            return
        name = _text(reply.get("service_name"), 80) or pairing.app_name
        existing = find_app_service(self.services, pairing.origin)
        if existing:
            saved = self.services.update(existing["id"], name=name, base_url=base_url, api_key=key, is_app=True, relay=True)
            pairing.replaces = existing["id"]
        else:
            saved = self.services.create(LOCAL_SERVER, name, base_url=base_url, api_key=key, is_app=True, relay=True)
        pairing.service_id = saved["id"]
        if self.on_saved:
            with contextlib.suppress(Exception):
                result = self.on_saved(saved["id"])
                if asyncio.iscoroutine(result):
                    await result
        self._finish(pairing, "saved", None)

    async def _cancel_at_app(self, pairing: AppPairing) -> None:
        if not pairing.request_id:
            return
        with contextlib.suppress(Exception):
            await self.client.call("DELETE", self._url(pairing), {"verifier": pairing.verifier})

    def _finish(self, pairing: AppPairing, state: str, reason: str | None) -> None:
        if pairing.state != "pending":
            return
        pairing.state, pairing.reason, pairing.finished_at = state, reason, time.monotonic()
        pairing.verifier = ""
        self._announce(pairing)

    def _announce(self, pairing: AppPairing) -> None:
        self.publish({"source": "open27", "topic": "pairing.changed", "device_id": pairing.device_id,
                      "data": pairing.public(with_code=False), "at_ms": int(time.time() * 1000)})

    def _prune(self) -> None:
        now = time.monotonic()
        for pid, pairing in list(self.items.items()):
            if pairing.finished_at is not None and now - pairing.finished_at > KEEP_FINISHED_S:
                del self.items[pid]
