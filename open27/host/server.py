# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
#
# Copyright (c) 2026 Square Beret

"""``open27 serve``: the host contract over HTTP and WebSocket, plus the setup page.

Security model:

* binds to 127.0.0.1 by default; ``lan=True`` is an explicit opt-in;
* every ``/v1`` call except ``/v1/health`` needs ``Authorization: Bearer <token>``
  (WebSockets: ``?token=``); the token lives in the user's config directory;
* on loopback, requests must carry a localhost ``Host`` header (blocks DNS
  rebinding), and no CORS headers are ever sent (other websites can't read responses);
* the setup page gets the token embedded only when it is loaded from this computer.

Needs the optional ``serve`` extra: ``pip install open27[serve]``.
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import json
import logging
import os
import socket
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable

from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, Response
from starlette.routing import Mount, Route, WebSocketRoute
from starlette.staticfiles import StaticFiles
from starlette.websockets import WebSocket, WebSocketDisconnect

from .. import __version__
from ..credentials import CredentialStore, DeviceCredentials, friendly_name
from ..diagnostics import AUTO_CHECKS, CHECK_CAPABILITIES, CHECKS, check_options, run_check
from ..launcher import build_fingerprint
from ..provider import CAPABILITIES, ServiceStore, address_toward, catalog_choices
from ..provider.harness import LOCAL_SERVER, with_api_path
from ..provider.relay import RelayManager, check_reachable, split_target
from ..provider import cleanup
from ..provider.relay_capture import TrafficCapture
from ..settings import Settings
from ..transport import discovery, errors, pairing
from ..transport.client import DEFAULT_PORT, DeviceClient
from .api import AGENT_OPTIONS, DEFAULT_TOPICS, Device
from .schemas import CONTRACT_VERSION
from .activity import LEVELS, ActivityLog
from .monitor import Monitor
from .app_pairing import AppPairings
from .watch import RouteWatcher

UI_DIR = Path(__file__).resolve().parent.parent / "setup_ui"
LOOPBACK = {"127.0.0.1", "::1", "localhost"}
RELAY_REFRESH_S = 60.0
HEALTH_CHECK_S = 30.0
LEASE_CHECK_S = 5.0
LEASE_LIMITS = (10, 3600)
log = logging.getLogger("open27.service")
_STATUS = {"invalid": 400, "unauthorized": 401, "signature": 401, "clock_skew": 401, "unsupported": 404,
           "conflict": 409, "model_changed": 409, "busy": 503, "not_ready": 503, "offline": 502, "timeout": 504}


def _error(exc: errors.Open27Error) -> JSONResponse:
    return JSONResponse({"error": exc.to_dict()}, status_code=_STATUS.get(exc.kind, 500))


def _device_info(creds: DeviceCredentials, online: bool | None = None) -> dict[str, Any]:
    info = {"device_id": creds.device_id, "name": friendly_name(creds.name), "host": creds.host, "port": creds.port,
            "firmware": creds.version, "scope": creds.auth_scope}
    if online is not None:
        info["online"] = online
    return info


@dataclass
class _Pairing:
    client: DeviceClient
    challenge: pairing.PairingChallenge
    created: float = field(default_factory=time.time)


class Service:
    """State shared by the routes. Factories are injectable for tests and the simulator."""

    def __init__(
        self,
        *,
        store: CredentialStore | None = None,
        settings: Settings | None = None,
        services: ServiceStore | None = None,
        device_factory: Callable[[DeviceCredentials], Device] | None = None,
        client_factory: Callable[[str, int], DeviceClient] | None = None,
        discover: Callable[[], Awaitable[list[discovery.DiscoveredDevice]]] | None = None,
        lan: bool = False,
        bind: str = "127.0.0.1",
        port: int = 2727,
        allowed_hosts: set[str] | None = None,
        app_transport: Any = None,
    ) -> None:
        self.allowed_hosts = set(allowed_hosts or LOOPBACK)
        self.store = store or CredentialStore()
        self.settings = settings or Settings()
        # Saved services live next to the pairing credentials (same folder, same protection).
        self.services = services or ServiceStore(Path(self.store.path).parent / "services.json")
        self.device_factory = device_factory or (lambda creds: Device(creds))
        self.client_factory = client_factory or (lambda host, port: DeviceClient(host, port))
        self.discover = discover or (lambda: discovery.discover(timeout=3.0))
        self.lan, self.bind, self.port = lan, bind, port
        self.devices: dict[str, Device] = {}
        self.pairings: dict[str, _Pairing] = {}
        self.stop: Callable[[], None] | None = None  # set by serve(); lets the setup page stop the service
        self.restart: Callable[[], None] | None = None  # set by serve(); stop, then start a fresh copy
        self.restart_requested = False
        self.build = build_fingerprint()  # the code this process is running; compared with the code on disk
        self.relays = RelayManager()
        self.relay_users: dict[str, set[str]] = {}  # device id -> relayed service ids its routes use
        # relayed service id -> {"conversation"|"memory": last request and reply facts}: evidence of what CODIE
        # sent (options) and what came back (thinking, tool calls). Counts and settings only.
        self.relay_evidence: dict[str, dict[str, dict[str, Any]]] = {}
        self._relay_kinds: dict[str, str] = {}  # operation id -> request kind, until its reply arrives
        self.maintain_relays = False  # serve() turns on the background work: relays, health checks, leases
        self.watcher = RouteWatcher(self)
        self.leases: dict[str, dict[str, Any]] = {}     # device id -> {"lease_s", "expires_at"} while an app leads
        self.handbacks: dict[str, dict[str, Any]] = {}  # device id -> last time control went back to CODIE by itself
        self.listeners: set[asyncio.Queue[dict[str, Any]]] = set()
        self.activity = ActivityLog(Path(self.store.path).parent / "activity.jsonl")
        self.monitor = Monitor(Path(self.store.path).parent / "comms.json")
        self.capture = TrafficCapture(Path(self.store.path).parent / "capture", lambda: self.settings.relay_capture)
        self.monitor.secrets.add(self.settings.token)
        legacy = self.services.take_legacy_speakable()  # CR26: Speakable moved from each service to one setting
        if not self.settings.speakable_set:
            self.settings.speakable_replies = not legacy or any(legacy)  # off only if every relayed service had it off
        if self.settings.repair_responses:  # on unless the owner turned it off, kept across restarts
            self.monitor.configure(repair=True)
        self.monitor_tasks: dict[str, asyncio.Task[Any]] = {}
        self.online_state: dict[str, bool] = {}  # device id -> did it answer last time we asked
        # Pairing with the host's own app; a re-paired service's relay starts again at the next test or apply.
        self.app_pairings = AppPairings(self.services, self.publish, transport=app_transport, on_saved=self._repaired)

    def device(self, device_id: str) -> Device:
        if device_id not in self.devices:
            creds = self.store.get(device_id)
            if creds is None:
                raise errors.Unsupported(f"No paired device {device_id}")
            self.devices[device_id] = self.device_factory(creds)
            self.monitor.secrets.update(s for s in (creds.local_secret, creds.local_session_id) if s)
            self.devices[device_id].client.observer = lambda fields, payload=None: self.monitor.record(
                {**fields, "device_id": device_id}, payload)
        return self.devices[device_id]

    async def forget(self, device_id: str) -> None:
        task = self.monitor_tasks.pop(device_id, None)
        if task:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        device = self.devices.pop(device_id, None)
        if device:
            await device.close()

    def note_online(self, device_id: str, online: bool) -> None:
        """Remember whether the device answered; log when that changes, and the first time it doesn't answer."""
        was = self.online_state.get(device_id)
        self.online_state[device_id] = online
        if was != online and (was is not None or not online):
            self.publish({"source": "open27", "topic": "device.online" if online else "device.offline",
                          "device_id": device_id, "data": {}, "at_ms": int(time.time() * 1000)})

    def publish(self, event: dict[str, Any]) -> None:
        self.activity.record(event)
        for queue in list(self.listeners):
            with contextlib.suppress(asyncio.QueueFull):
                queue.put_nowait(event)

    # ----- relays -----
    async def monitor_cycle(self) -> None:
        async def collect(device: Device) -> None:
            stream = device.events()
            try:
                async for _ in stream:
                    pass  # EventStream records the actual frames once, independently of viewers.
            except Exception as exc:
                self.monitor.record({"kind": "event", "phase": "error", "device_id": device.device_id,
                                     "error_type": type(exc).__name__})
            finally:
                await stream.close()
        wanted = {c.device_id for c in self.store.list()} if self.monitor.enabled else set()
        for did in set(self.monitor_tasks) - wanted:
            task = self.monitor_tasks.pop(did)
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        for did in wanted:
            task = self.monitor_tasks.get(did)
            if task is None or task.done():
                self.monitor_tasks[did] = asyncio.create_task(collect(self.device(did)))

    async def ensure_relay(self, device: Device, service_id: str) -> dict[str, Any] | None:
        """Start (or move) the relay for a relayed service so ``device`` can reach it. None if not relayed."""
        service = self.services.get(service_id)
        secret = self.services.key(service_id)
        if secret:
            self.monitor.secrets.add(secret)
        if not service.get("relay"):
            return None
        here = address_toward(device.credentials.host)
        if not here:
            raise errors.DeviceOffline("Couldn't find this computer's address on CODIE's network, so the relay can't start")
        host, port, _ = split_target(service["base_url"], {here})
        relay = await self.relays.ensure(service_id, listen_host=here, target_host=host, target_port=port,
                                         allow={_resolve(device.credentials.host), here, "127.0.0.1"},
                                         port=service.get("relay_port"))
        def observe(fields: dict[str, Any], payload: Any = None, sid: str = service_id) -> None:
            self.monitor.record({**fields, "device_id": device.device_id}, payload)
            self.note_evidence(sid, fields)
        relay.observer = observe
        relay.adapter_enabled = lambda: self.monitor.repair_generation if self.monitor.repair else 0
        relay.capture_content = lambda: (self.monitor.content and self.monitor.enabled, self.monitor.generation)
        relay.request_options = lambda sid=service_id: self._request_options(sid)
        relay.capture = lambda: self.capture
        self.services.set_relay(service_id, f"{relay.listen_host}:{relay.listen_port}", relay.listen_port)
        return relay.info()

    def _request_options(self, service_id: str) -> dict[str, Any] | None:
        """What the relay changes for this service, per job: thinking off and sampling for Language (``llm``,
        conversation requests) and Memory (forced-tool requests), and whether conversation replies are cleaned."""
        try:
            service = self.services.get(service_id)
        except errors.Open27Error:
            return None
        out: dict[str, Any] = {"speakable": self.settings.speakable_replies}  # one switch for all of Open27 (CR26)
        for job, settings in (service.get("job_settings") or {}).items():
            job_options = {k: v for k, v in settings.items() if k != "thinking_off"}
            if settings.get("thinking_off"):
                job_options["reasoning_effort"] = "none"
            out[job] = job_options
        return out

    def note_evidence(self, service_id: str, fields: dict[str, Any]) -> None:
        """Keep the latest request and reply facts per relayed service and request kind."""
        op = fields.get("operation_id")
        if fields.get("phase") == "send" and fields.get("request_kind"):
            if op:
                self._relay_kinds[op] = fields["request_kind"]
                while len(self._relay_kinds) > 64:
                    self._relay_kinds.pop(next(iter(self._relay_kinds)))
            entry = self.relay_evidence.setdefault(service_id, {}).setdefault(fields["request_kind"], {})
            entry.update(sent_at_ms=int(time.time() * 1000), model=fields.get("model"),
                         sent={k: fields[k] for k in ("reasoning_effort", "think", "max_tokens", "length_field",
                                                       "thinking_off", "codie_reasoning_effort", "sampling_set",
                                                       "temperature", "top_p", "presence_penalty", "frequency_penalty")
                               if k in fields})
            entry.pop("reply", None)
        elif fields.get("phase") == "cleanup":
            entry = self.relay_evidence.setdefault(service_id, {}).setdefault("conversation", {})
            entry["cleaned"] = {"removed_chars": fields.get("removed_chars", 0), "at_ms": int(time.time() * 1000)}
        elif fields.get("kind") == "adapter":
            entry = self.relay_evidence.setdefault(service_id, {}).setdefault("memory", {})
            entry["repair"] = {"tool": fields.get("tool"), "outcome": fields.get("status"), "at_ms": int(time.time() * 1000)}
        elif fields.get("phase") == "receive" and op in self._relay_kinds:
            kind = self._relay_kinds.pop(op)
            entry = self.relay_evidence.setdefault(service_id, {}).setdefault(kind, {})
            entry["reply"] = {k: fields[k] for k in ("finish_reason", "tool_calls", "content_chars", "reasoning_chars",
                                                      "status_code", "duration_ms") if k in fields}

    async def prune_relays(self, device_id: str, status: dict[str, Any]) -> None:
        """Remember which relayed services this device uses and close relays no device uses."""
        self.relay_users[device_id] = {r["service_id"] for r in status.get("routes", [])
                                       if r.get("target") == "provider" and r.get("relay") and r.get("service_id")}
        used = set().union(*self.relay_users.values()) if self.relay_users else set()
        for key in self.relays.keys() - used:
            await self.relays.close(key)
            self.services.set_relay(key, None)

    async def refresh_relays(self) -> None:
        """For each paired device: start relays its routes need and, if this computer's address changed,
        move them and update CODIE's profile. Devices that are offline are skipped."""
        for creds in self.store.list():
            try:
                device = self.device(creds.device_id)
                status = await device.provider.status(self.services)
                for sid in {r["service_id"] for r in status["routes"] if r.get("relay") and r.get("service_id")}:
                    before = self.services.get(sid).get("relay_address")
                    await self.ensure_relay(device, sid)
                    if self.services.get(sid).get("relay_address") != before or not any(
                            r.get("service_id") == sid and r.get("base_url") == self.services.device_base_url(sid)
                            for r in status["routes"]):
                        await device.provider.sync_service(sid, self.services)
                await self.prune_relays(creds.device_id, await device.provider.status(self.services))
            except Exception as exc:  # offline device, no network: try again next round
                log.info("relay refresh for %s skipped: %s", creds.device_id, exc)

    # ----- who's in charge, with an optional lease -----
    async def hand_over(self, device: Device, who: str, *, reason: str = "user", lease_s: int | None = None) -> dict[str, Any]:
        if who == "app":
            await device.proactive.suspend()  # CODIE's own greetings and reactions off; its listening has no switch
        else:
            await device.proactive.restore()
        self.settings.mode = "body" if who == "app" else "provider"
        if who == "app" and lease_s:
            self.leases[device.device_id] = {"lease_s": lease_s, "expires_at": time.time() + lease_s}
        else:
            self.leases.pop(device.device_id, None)
        if reason != "user":
            self.handbacks[device.device_id] = {"reason": reason, "at_ms": int(time.time() * 1000)}
        elif who == "app":
            self.handbacks.pop(device.device_id, None)
        self.publish({"source": "open27", "topic": "in_charge.changed", "device_id": device.device_id,
                      "data": {"in_charge": who, "reason": reason}, "at_ms": int(time.time() * 1000)})
        return {"in_charge": who, "mode": self.settings.mode, "proactive_suspended": device.proactive.suspended(),
                "lease": self.lease_info(device.device_id)}

    def lease_info(self, device_id: str) -> dict[str, Any] | None:
        lease = self.leases.get(device_id)
        if not lease:
            return None
        return {"lease_s": lease["lease_s"], "expires_in_s": max(0.0, round(lease["expires_at"] - time.time(), 1))}

    async def check_leases(self) -> None:
        """An app that leads and stops checking in hands control back to CODIE."""
        for device_id, lease in list(self.leases.items()):
            if time.time() < lease["expires_at"]:
                continue
            try:
                await self.hand_over(self.device(device_id), "codie", reason="app_timeout")
                log.warning("the app leading %s stopped checking in; CODIE leads again", device_id)
            except Exception as exc:  # device offline: try again next round
                log.info("hand back for %s postponed: %s", device_id, exc)

    async def _repaired(self, service_id: str) -> None:
        await self.relays.close(service_id)
        self.services.set_relay(service_id, None)

    async def close(self) -> None:
        for task in self.monitor_tasks.values():
            task.cancel()
        for task in self.monitor_tasks.values():
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        self.monitor_tasks.clear()
        await self.app_pairings.close()
        await self.relays.close_all()
        for device_id in list(self.devices):
            await self.forget(device_id)
        for p in self.pairings.values():
            await p.client.aclose()
        await asyncio.to_thread(self.monitor.close)


def _resolve(host: str) -> str:
    try:
        return socket.gethostbyname(host)
    except OSError:
        return host


async def _json(request: Request) -> dict[str, Any]:
    try:
        body = await request.json()
    except (ValueError, json.JSONDecodeError):
        raise errors.InvalidRequest("Body must be JSON")
    if not isinstance(body, dict):
        raise errors.InvalidRequest("Body must be a JSON object")
    return body


def create_app(service: Service | None = None) -> Starlette:
    svc = service or Service()

    def guarded(handler: Callable[..., Awaitable[Response]]) -> Callable[[Request], Awaitable[Response]]:
        async def run(request: Request) -> Response:
            try:
                return await handler(request)
            except errors.Open27Error as exc:
                return _error(exc)
        return run

    # ----- service and settings -----
    def _build_info() -> dict[str, Any]:
        on_disk = build_fingerprint()
        return {"build": svc.build, "build_on_disk": on_disk, "update_ready": on_disk != svc.build, "pid": os.getpid()}

    async def health(request: Request) -> Response:
        return JSONResponse({"ok": True, "version": __version__, "contract": CONTRACT_VERSION, **_build_info()})

    async def service_info(request: Request) -> Response:
        return JSONResponse({"version": __version__, "contract": CONTRACT_VERSION, "mode": svc.settings.mode,
                             "address": f"http://{svc.bind}:{svc.port}", "lan": svc.lan,
                             "token_hint": svc.settings.token[:7] + "…" + svc.settings.token[-4:],
                             "can_restart": svc.restart is not None, "can_stop": svc.stop is not None,
                             "auto_fallback": svc.settings.auto_fallback, "log_interval_s": svc.settings.log_interval_s,
                             "speakable_replies": svc.settings.speakable_replies,
                             "repair_responses": svc.settings.repair_responses, **_build_info()})

    async def shutdown(request: Request) -> Response:
        if svc.stop is None:
            raise errors.Unsupported("This service can't be stopped from here")
        asyncio.get_running_loop().call_later(0.3, svc.stop)  # reply first, then stop
        return JSONResponse({"stopping": True})

    async def restart(request: Request) -> Response:
        if svc.restart is None:
            raise errors.Unsupported("This service can't be restarted from here")
        asyncio.get_running_loop().call_later(0.3, svc.restart)
        return JSONResponse({"restarting": True, "pid": os.getpid()})

    async def put_settings(request: Request) -> Response:
        if request.method == "GET":
            return JSONResponse(_settings_body())
        body = await _json(request)
        for key in ("speakable_replies", "repair_responses"):
            if key in body and not isinstance(body[key], bool):
                raise errors.InvalidRequest(f"'{key}' must be true or false")
        if "mode" in body:
            try:
                svc.settings.mode = body["mode"]
            except ValueError as exc:
                raise errors.InvalidRequest(str(exc))
        if "auto_fallback" in body:
            if not isinstance(body["auto_fallback"], bool):
                raise errors.InvalidRequest("'auto_fallback' must be true or false")
            svc.settings.auto_fallback = body["auto_fallback"]
        if "log_interval_s" in body:
            value = body["log_interval_s"]
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise errors.InvalidRequest("'log_interval_s' must be a whole number of seconds, at least 1")
            svc.settings.log_interval_s = value
        if "speakable_replies" in body:
            svc.settings.speakable_replies = body["speakable_replies"]
        if "repair_responses" in body:
            _set_repair(body["repair_responses"])
        return JSONResponse(_settings_body())

    def _settings_body() -> dict[str, Any]:
        return {"mode": svc.settings.mode, "auto_fallback": svc.settings.auto_fallback,
                "log_interval_s": svc.settings.log_interval_s, "speakable_replies": svc.settings.speakable_replies,
                "repair_responses": svc.settings.repair_responses}

    def _set_repair(on: bool) -> None:
        svc.settings.repair_responses = on
        svc.monitor.configure(repair=on)

    # ----- devices and pairing -----
    async def list_devices(request: Request) -> Response:
        out = []
        for creds in svc.store.list():
            online = await svc.device(creds.device_id).online()
            svc.note_online(creds.device_id, online)
            info = _device_info(creds, online)
            info["setup_finished"] = svc.settings.setup_finished(creds.device_id)
            out.append(info)
        return JSONResponse({"devices": out})

    async def device_online(request: Request) -> Response:
        device = svc.device(request.path_params["device_id"])
        online = await device.online()
        svc.note_online(device.device_id, online)
        return JSONResponse({"device_id": device.device_id, "online": online})

    async def activity_log(request: Request) -> Response:
        q = request.query_params
        level = q.get("level") or None
        if level is not None and level not in LEVELS:
            raise errors.InvalidRequest(f"'level' must be one of {', '.join(LEVELS)}")
        try:
            since, limit = int(q.get("since") or 0), max(1, min(500, int(q.get("limit") or 100)))
        except ValueError:
            raise errors.InvalidRequest("'since' and 'limit' must be whole numbers")
        entries = svc.activity.query(device_id=q.get("device_id") or None, level=level, since=since, limit=limit)
        return JSONResponse({"entries": entries, "interval_s": svc.settings.log_interval_s})

    async def capture(request: Request) -> Response:
        """Traffic capture (CR24): GET status, PUT {"enabled": bool}, DELETE removes everything captured."""
        if request.method == "PUT":
            body = await _json(request)
            if set(body) != {"enabled"} or type(body["enabled"]) is not bool:
                raise errors.InvalidRequest("Use a boolean 'enabled'")
            svc.settings.relay_capture = body["enabled"]
        elif request.method == "DELETE":
            return JSONResponse({"deleted_files": svc.capture.delete_all(), **svc.capture.status()})
        return JSONResponse(svc.capture.status())

    async def capture_review(request: Request) -> Response:
        day = request.query_params.get("day") or None
        if day is not None and not (len(day) == 8 and day.isdigit()):
            raise errors.InvalidRequest("'day' must be YYYYMMDD")
        return JSONResponse({"html": svc.capture.review_html(day)})

    async def history_cleanup_scan(request: Request) -> Response:
        """Clean up recent chat history (CR25), step 1: the preview. Changes nothing on CODIE."""
        body = await _json(request) if await request.body() else {}
        limit = body.get("limit", cleanup.RECENT)
        if set(body) - {"limit"} or type(limit) is not int or not 1 <= limit <= cleanup.MAX_RECENT:
            raise errors.InvalidRequest(f"Optional 'limit': a whole number of records, 1-{cleanup.MAX_RECENT}")
        return JSONResponse(await cleanup.scan(svc.device(request.path_params["device_id"]).client, limit))

    async def history_cleanup_apply(request: Request) -> Response:
        """Step 2: delete the chosen records (saved to a local file first)."""
        device_id = request.path_params["device_id"]
        body = await _json(request)
        ids, slot, limit = body.get("chat_ids"), body.get("slot"), body.get("limit", cleanup.RECENT)
        if set(body) - {"chat_ids", "slot", "limit"} or not isinstance(ids, list) or not ids                 or not all(isinstance(i, str) and i for i in ids) or type(slot) is not int                 or type(limit) is not int or not 1 <= limit <= cleanup.MAX_RECENT:
            raise errors.InvalidRequest("Send 'chat_ids' (from the check), 'slot' and optionally 'limit'")
        result = await cleanup.apply(svc.device(device_id).client, ids, slot=slot, limit=limit,
                                     backup_dir=Path(svc.store.path).parent / "cleanup")
        svc.publish({"source": "open27", "topic": "history.cleanup", "device_id": device_id, "at_ms": int(time.time() * 1000),
                     "data": {"removed": result["removed"], "not_removed": result["not_removed"],
                              "error": (result.get("error") or {}).get("message", "")}})
        return JSONResponse(result)

    async def comms(request: Request) -> Response:
        if request.method == "DELETE":
            svc.monitor.clear()
        elif request.method == "PUT":
            body = await _json(request)
            if not body or set(body) - {"enabled", "content", "repair"} or any(type(v) is not bool for v in body.values()):
                raise errors.InvalidRequest("Use boolean 'enabled', 'content' and/or 'repair' settings")
            svc.monitor.configure(**body)
            if "repair" in body:  # older callers; Settings uses PUT /v1/settings repair_responses
                svc.settings.repair_responses = body["repair"]
        q = request.query_params
        try:
            since = max(0, int(q.get("since", "0")))
            limit = max(1, min(500, int(q.get("limit", "500"))))
        except ValueError:
            raise errors.InvalidRequest("'since' and 'limit' must be whole numbers")
        result = svc.monitor.snapshot(device_id=q.get("device_id", ""), kind=q.get("kind", ""),
                                      phase=q.get("phase", ""), since=since, limit=limit)
        result["relays"] = [{"service_id": key, **relay.info()} for key, relay in svc.relays.relays.items()]
        return JSONResponse(result, headers={"Cache-Control": "no-store"})

    async def comms_live(ws: WebSocket) -> None:
        if not _token_ok(ws.query_params.get("token", "")) or not _host_ok(ws.headers.get("host", "")):
            await ws.close(code=4401)
            return
        await ws.accept()
        since, generation = 0, None
        try:
            while True:
                snapshot = svc.monitor.snapshot(device_id=ws.query_params.get("device_id", ""), since=since)
                if generation is not None and generation != snapshot["generation"]:
                    snapshot = svc.monitor.snapshot(device_id=ws.query_params.get("device_id", ""))
                    since = 0
                generation = snapshot["generation"]
                if snapshot["entries"]:
                    since = snapshot["entries"][0]["id"]
                # No per-viewer queues; slow viewers cannot stall publishers. Send gaps on resume.
                await asyncio.wait_for(ws.send_json(snapshot), timeout=5)
                try:
                    message = await asyncio.wait_for(ws.receive(), timeout=1)
                    if message.get("type") == "websocket.disconnect":
                        break
                except asyncio.TimeoutError:
                    pass
        except (WebSocketDisconnect, RuntimeError, asyncio.TimeoutError):
            pass

    async def put_setup(request: Request) -> Response:
        device = svc.device(request.path_params["device_id"])
        body = await _json(request)
        if not isinstance(body.get("finished"), bool):
            raise errors.InvalidRequest("'finished' must be true or false")
        svc.settings.set_setup_finished(device.device_id, body["finished"])
        return JSONResponse({"device_id": device.device_id, "setup_finished": body["finished"]})

    async def discover_devices(request: Request) -> Response:
        paired = {(c.host, c.port): c.device_id for c in svc.store.list()}
        try:
            found = await svc.discover()
        except errors.Unsupported as exc:
            return JSONResponse({"devices": [], "note": exc.message})
        return JSONResponse({"devices": [
            {"host": d.host, "port": d.port, "name": friendly_name(d.properties.get("name", d.name)), "user_id_known": bool(d.user_id),
             "logged_in": d.logged_in, "firmware": d.properties.get("version", ""),
             "paired_device_id": paired.get((d.host, d.port))}
            for d in found]})

    async def probe_device(request: Request) -> Response:
        body = await _json(request)
        host, port = str(body.get("host", "")).strip(), int(body.get("port") or DEFAULT_PORT)
        if not host:
            raise errors.InvalidRequest("'host' is required")
        client = svc.client_factory(host, port)
        try:
            await client.ping()
            info = await pairing.bootstrap(client)
        finally:
            await client.aclose()
        return JSONResponse({"host": host, "port": port, "logged_in": info.get("device_logged_in")})

    async def start_pairing(request: Request) -> Response:
        body = await _json(request)
        host, port = str(body.get("host", "")).strip(), int(body.get("port") or DEFAULT_PORT)
        if not host:
            raise errors.InvalidRequest("'host' is required")
        client = svc.client_factory(host, port)
        try:
            challenge = await pairing.request_pairing(client)
        except errors.Open27Error:
            await client.aclose()
            raise
        pairing_id = uuid.uuid4().hex
        svc.pairings[pairing_id] = _Pairing(client, challenge)
        return JSONResponse({"pairing_id": pairing_id, "expires_at_ms": challenge.expires_at_ms})

    async def confirm_pairing(request: Request) -> Response:
        pending = svc.pairings.get(request.path_params["pairing_id"])
        if pending is None:
            raise errors.InvalidRequest("Unknown or finished pairing; start again")
        body = await _json(request)
        creds = await pairing.confirm_pairing(pending.client, pending.challenge, str(body.get("code", "")))
        svc.store.save(creds)
        svc.pairings.pop(request.path_params["pairing_id"], None)
        await pending.client.aclose()
        await svc.forget(creds.device_id)
        svc.publish({"source": "open27", "topic": "device.paired", "device_id": creds.device_id,
                     "data": _device_info(creds), "at_ms": int(time.time() * 1000)})
        return JSONResponse({"device": _device_info(creds, True)})

    async def cancel_pairing(request: Request) -> Response:
        pending = svc.pairings.pop(request.path_params["pairing_id"], None)
        if pending is None:
            return JSONResponse({"cancelled": False})
        try:
            cancelled = await pairing.cancel_pairing(pending.client, pending.challenge)
        finally:
            await pending.client.aclose()
        return JSONResponse({"cancelled": cancelled})

    async def unpair(request: Request) -> Response:
        device_id = request.path_params["device_id"]
        await svc.forget(device_id)
        svc.settings.forget_device(device_id)
        removed = pairing.unpair(svc.store, device_id)
        if removed:
            svc.online_state.pop(device_id, None)
            svc.publish({"source": "open27", "topic": "device.unpaired", "device_id": device_id, "data": {},
                         "at_ms": int(time.time() * 1000)})
        return JSONResponse({"removed": removed})

    # ----- per device -----
    async def capabilities(request: Request) -> Response:
        device_id = request.path_params["device_id"]
        return JSONResponse(await svc.device(device_id).capabilities(svc.settings.confirmations(device_id)))

    async def confirm(request: Request) -> Response:
        device = svc.device(request.path_params["device_id"])
        body = await _json(request)
        caps = body.get("capabilities")
        if not isinstance(caps, list) or not caps or not all(isinstance(c, str) for c in caps):
            raise errors.InvalidRequest("'capabilities' must be a list of capability IDs")
        if not isinstance(body.get("works"), bool):
            raise errors.InvalidRequest("'works' must be true or false")
        for cap in caps:
            svc.settings.confirm(device.device_id, cap, body["works"], device.credentials.version)
        return JSONResponse({"recorded": caps, "works": body["works"]})

    async def command(request: Request) -> Response:
        device = svc.device(request.path_params["device_id"])
        body = await _json(request)
        if not isinstance(body.get("command"), str):
            raise errors.InvalidRequest("'command' is required")
        params = body.get("params") or {}
        if not isinstance(params, dict):
            raise errors.InvalidRequest("'params' must be an object")
        cid = body.get("correlation_id") or uuid.uuid4().hex
        started = time.monotonic()
        observed = {"kind": "command", "transport": "host", "device_id": device.device_id,
                    "correlation_id": cid, "endpoint": body["command"],
                    "origin": request.client.host if request.client else "unknown", "destination": "Open27"}
        svc.monitor.record({**observed, "phase": "send"}, params if body["command"] == "agent.message" else None)
        result = await device.command(body["command"], params, correlation_id=cid)
        svc.monitor.record({**observed, "phase": "receive", "origin": "Open27", "destination": observed["origin"],
                            "status": result.state, "duration_ms": round((time.monotonic() - started) * 1000)},
                           result.data if body["command"] == "agent.message" else None)
        data: dict[str, Any] = {"command": body["command"], "state": result.state, "error": result.error}
        if body["command"] == "agent.message":  # keep a record when an app opts into speech, memory or tools
            chosen = {k: params[k] for k in AGENT_OPTIONS if k in params and params[k] != AGENT_OPTIONS[k][0]}
            if chosen:
                data["options"] = chosen
        svc.publish({"source": "open27", "topic": "command.result", "device_id": device.device_id,
                     "correlation_id": result.correlation_id, "data": data, "at_ms": int(time.time() * 1000)})
        return JSONResponse(result.to_dict())

    async def check(request: Request) -> Response:
        device = svc.device(request.path_params["device_id"])
        name = request.path_params["name"]
        body = await _json(request) if await request.body() else {}
        params = body.get("params") or {}
        if not isinstance(params, dict):
            raise errors.InvalidRequest("'params' must be an object")
        result = await run_check(device, name, params)
        if name in CHECKS:
            svc.settings.record_run(device.device_id, name, result.state)
        confirms = CHECK_CAPABILITIES.get(name, [])
        if name in AUTO_CHECKS and result.state in ("completed", "failed") and confirms:
            # These checks verify themselves, so their result is the answer.
            for cap in confirms:
                svc.settings.confirm(device.device_id, cap, result.state == "completed", device.credentials.version)
        svc.publish({"source": "open27", "topic": "command.result", "device_id": device.device_id,
                     "correlation_id": result.correlation_id,
                     "data": {"command": "check." + name, "state": result.state, "error": result.error},
                     "at_ms": int(time.time() * 1000)})
        return JSONResponse({**result.to_dict(), "confirms": confirms, "auto": name in AUTO_CHECKS})

    async def check_runs(request: Request) -> Response:
        device = svc.device(request.path_params["device_id"])
        return JSONResponse({"runs": svc.settings.runs(device.device_id)})

    async def check_choices(request: Request) -> Response:
        device = svc.device(request.path_params["device_id"])
        name = request.path_params["name"]
        if name not in CHECKS:
            raise errors.InvalidRequest(f"Unknown check {name!r}")
        return JSONResponse(await check_options(device, name, dict(request.query_params)))

    # ----- your own AI model -----
    def _publish_provider(device: Device, action: str, status: dict[str, Any]) -> None:
        svc.publish({"source": "open27", "topic": "provider." + action, "device_id": device.device_id,
                     "data": status, "at_ms": int(time.time() * 1000)})

    async def provider_status(request: Request) -> Response:
        return JSONResponse(await svc.device(request.path_params["device_id"]).provider.status())

    async def provider_latest_error(request: Request) -> Response:
        return JSONResponse({"error": await svc.device(request.path_params["device_id"]).provider.latest_error() or None})

    async def provider_catalog(request: Request) -> Response:
        device = svc.device(request.path_params["device_id"])
        return JSONResponse({"providers": catalog_choices(await device.provider.catalog()),
                             "this_computer": address_toward(device.credentials.host)})

    async def prompt_settings(request: Request) -> Response:
        """Read-only: CODIE's global system prompt and which sections she builds into each request."""
        return JSONResponse(await svc.device(request.path_params["device_id"]).provider.prompt_settings())

    async def provider_profile(request: Request) -> Response:
        device = svc.device(request.path_params["device_id"])
        body = await _json(request)
        provider_id = body.get("provider_id")
        if not isinstance(provider_id, str) or not provider_id:
            raise errors.InvalidRequest("'provider_id' is required")
        caps = body.get("capabilities") or ["llm"]
        if not isinstance(caps, list) or not all(c in CAPABILITIES for c in caps):
            raise errors.InvalidRequest(f"'capabilities' must be some of {', '.join(CAPABILITIES)}")
        profile = await device.provider.save_profile(
            provider_id, base_url=body.get("base_url") or None, api_key=body.get("api_key") or None,
            capabilities=caps, profile_id=body.get("profile_id") or None)
        test = await device.provider.test_profile(profile["id"])
        return JSONResponse({"profile": profile, "test": test.to_dict()})

    async def provider_apply(request: Request) -> Response:
        device = svc.device(request.path_params["device_id"])
        body = await _json(request)
        if not body.get("profile_id") or not body.get("model"):
            raise errors.InvalidRequest("'profile_id' and 'model' are required")
        if body.get("backend") not in (None, "cloud", "local_harness"):
            raise errors.InvalidRequest("'backend' must be cloud or local_harness")
        status = await device.provider.apply(str(body["profile_id"]), str(body["model"]),
                                             capabilities=body.get("capabilities") or ["llm"], backend=body.get("backend"))
        _publish_provider(device, "applied", status)
        return JSONResponse(status)

    async def provider_restore(request: Request) -> Response:
        device = svc.device(request.path_params["device_id"])
        restored = await device.provider.restore()
        await device.provider.remove_unused(svc.services)  # forget Open27 profiles the restore removed
        if _in_charge() == "app":  # "everything back" includes CODIE running her own conversation again
            await svc.hand_over(device, "codie", reason="restore")
        status = await device.provider.status(svc.services)
        await svc.prune_relays(device.device_id, status)
        _publish_provider(device, "restored", status)
        return JSONResponse({"restored": restored, **_routing(device, status)})

    # ----- saved services and per-job routing -----
    def _service_fields(body: dict[str, Any]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for key in ("name", "base_url", "api_key"):
            if key in body and body[key] is not None:
                if not isinstance(body[key], str):
                    raise errors.InvalidRequest(f"'{key}' must be a string")
                out[key] = body[key]
        if "is_app" in body:
            out["is_app"] = bool(body["is_app"])
        if "relay" in body:
            out["relay"] = bool(body["relay"])
        if "thinking_off" in body:
            out["thinking_off"] = bool(body["thinking_off"])
        if body.get("job_settings") is not None:
            out["job_settings"] = body["job_settings"]  # validated by the service store
        return out

    async def list_services(request: Request) -> Response:
        return JSONResponse({"services": svc.services.list()})

    async def create_service(request: Request) -> Response:
        body = await _json(request)
        fields = _service_fields(body)
        provider_id = body.get("provider_id")
        if not isinstance(provider_id, str) or not provider_id:
            raise errors.InvalidRequest("'provider_id' is required")
        if provider_id == LOCAL_SERVER and not fields.get("is_app") and fields.get("base_url"):
            fields["base_url"] = with_api_path(fields["base_url"])
        return JSONResponse(svc.services.create(provider_id, fields.pop("name", ""), **fields), status_code=201)

    async def update_service(request: Request) -> Response:
        body = await _json(request)
        if "provider_id" in body:
            raise errors.InvalidRequest("A service's provider type can't change; create a new service instead")
        sid = request.path_params["service_id"]
        fields = _service_fields(body)
        current = svc.services.get(sid)
        if "speakable_replies" in body:  # older callers: Speakable is one Open27 setting since CR26
            svc.settings.speakable_replies = bool(body["speakable_replies"])
        if current["provider_id"] == LOCAL_SERVER and not fields.get("is_app", current.get("is_app")) and fields.get("base_url"):
            fields["base_url"] = with_api_path(fields["base_url"])
        if "base_url" in fields or fields.get("relay") is False:  # the relay starts again (or not) at the next test/apply
            await svc.relays.close(sid)
            svc.services.set_relay(sid, None)
        return JSONResponse(svc.services.update(sid, **fields))

    async def delete_service(request: Request) -> Response:
        sid = request.path_params["service_id"]
        await svc.relays.close(sid)
        if not svc.services.delete(sid):
            raise errors.Unsupported(f"No saved service {sid}")
        return JSONResponse({"deleted": True})

    async def test_service(request: Request) -> Response:
        device = svc.device(request.path_params["device_id"])
        await svc.ensure_relay(device, request.path_params["service_id"])
        test = await device.provider.test_service(request.path_params["service_id"], svc.services)
        return JSONResponse({"service": svc.services.get(request.path_params["service_id"]), "test": test.to_dict()})

    async def reachability(request: Request) -> Response:
        """Can a server be reached from this computer: at its local address, and at this computer's network address?"""
        body = await _json(request)
        base_url = body.get("base_url")
        if not isinstance(base_url, str) or not base_url.strip():
            raise errors.InvalidRequest("'base_url' is required")
        here = None
        if body.get("device_id"):
            here = address_toward(svc.device(str(body["device_id"])).credentials.host)
        return JSONResponse(await check_reachable(base_url.strip(), here))

    # ----- pairing with the host's own app (HOST_CONTRACT: Pairing with your own app) -----
    def _address(body: dict[str, Any]) -> str:
        address = body.get("address")
        if not isinstance(address, str) or not address.strip():
            raise errors.InvalidRequest("'address' is required")
        return address.strip()

    async def app_pairing_check(request: Request) -> Response:
        return JSONResponse(await svc.app_pairings.check(_address(await _json(request))))

    async def app_pairing_start(request: Request) -> Response:
        body = await _json(request)
        address = _address(body)
        creds = svc.store.get(str(body.get("device_id") or ""))
        if creds is None:
            raise errors.InvalidRequest("'device_id' must be a paired device")
        started = await svc.app_pairings.start(address, creds.device_id, friendly_name(creds.name), __version__)
        return JSONResponse(started, status_code=201)

    async def app_pairing_status(request: Request) -> Response:
        return JSONResponse(svc.app_pairings.status(request.path_params["pairing_id"]))

    async def app_pairing_cancel(request: Request) -> Response:
        return JSONResponse(await svc.app_pairings.cancel(request.path_params["pairing_id"]))

    async def get_autostart(request: Request) -> Response:
        from ..shortcut import autostart_enabled
        return JSONResponse({"enabled": autostart_enabled()})

    async def put_autostart(request: Request) -> Response:
        from ..shortcut import set_autostart
        enabled = (await _json(request)).get("enabled")
        if not isinstance(enabled, bool):
            raise errors.InvalidRequest("'enabled' must be true or false")
        try:
            set_autostart(enabled)
        except Exception as exc:  # platform tools can fail in many ways
            raise errors.Unsupported(f"Couldn't change starting with this computer: {exc}")
        return JSONResponse({"enabled": enabled})

    async def list_configurations(request: Request) -> Response:
        return JSONResponse({"configurations": svc.services.configurations()})

    async def save_configuration(request: Request) -> Response:
        body = await _json(request)
        return JSONResponse(svc.services.save_configuration(str(body.get("name") or ""), body.get("routes") or {},
                                                            str(body.get("orchestrator") or "")), status_code=201)

    async def delete_configuration(request: Request) -> Response:
        if not svc.services.delete_configuration(request.path_params["config_id"]):
            raise errors.Unsupported(f"No saved configuration {request.path_params['config_id']}")
        return JSONResponse({"deleted": True})

    def _in_charge() -> str:
        return "app" if svc.settings.mode == "body" else "codie"

    def _routing(device: Device, status: dict[str, Any]) -> dict[str, Any]:
        for r in status.get("routes", []):
            # What the relay saw for this job: Language's requests are "conversation", Memory's "memory".
            # Memory set to "same as Language" uses Language's service.
            source = r
            if r["capability"] == "memory" and r.get("target") == "conversation":
                source = next((x for x in status["routes"] if x["capability"] == "llm"), {})
            kind = {"llm": "conversation", "memory": "memory"}.get(r["capability"])
            if kind and source.get("relay") and source.get("service_id"):
                r["evidence"] = {"observable": True, **svc.relay_evidence.get(source["service_id"], {}).get(kind, {})}
            elif kind:
                r["evidence"] = {"observable": False}
        relayed = [r for r in status.get("routes", []) if r.get("relay")]
        relays = {sid: r.info() for sid, r in svc.relays.relays.items()}
        return {**status, "in_charge": _in_charge(), "proactive_suspended": device.proactive.suspended(),
                "relays": relays, "needs_open27": bool(relayed), "health": svc.watcher.snapshot(device.device_id),
                "auto_fallback": svc.settings.auto_fallback, "fallbacks": svc.watcher.fallbacks.get(device.device_id, []),
                "lease": svc.lease_info(device.device_id), "handback": svc.handbacks.get(device.device_id)}

    async def routing_status(request: Request) -> Response:
        device = svc.device(request.path_params["device_id"])
        return JSONResponse(_routing(device, await device.provider.status(svc.services)))

    async def routing_apply(request: Request) -> Response:
        device = svc.device(request.path_params["device_id"])
        body = await _json(request)
        routes = body.get("routes")
        if not isinstance(routes, dict):
            raise errors.InvalidRequest("'routes' must be an object of job -> route")
        for route in routes.values():
            if isinstance(route, dict) and route.get("target") == "service" and route.get("service_id"):
                await svc.ensure_relay(device, str(route["service_id"]))
        status = await device.provider.apply_routes(routes, svc.services, backend=body.get("backend"))
        await svc.prune_relays(device.device_id, status)
        _publish_provider(device, "applied", status)
        return JSONResponse(_routing(device, status))

    async def set_in_charge(request: Request) -> Response:
        device = svc.device(request.path_params["device_id"])
        body = await _json(request)
        who, lease_s = body.get("who"), body.get("lease_s")
        if who not in ("codie", "app"):
            raise errors.InvalidRequest("'who' must be 'codie' or 'app'")
        if lease_s is not None and (not isinstance(lease_s, int) or isinstance(lease_s, bool)
                                    or not LEASE_LIMITS[0] <= lease_s <= LEASE_LIMITS[1]):
            raise errors.InvalidRequest(f"'lease_s' must be whole seconds from {LEASE_LIMITS[0]} to {LEASE_LIMITS[1]}")
        return JSONResponse(await svc.hand_over(device, who, lease_s=lease_s))

    async def heartbeat(request: Request) -> Response:
        device_id = request.path_params["device_id"]
        lease = svc.leases.get(device_id)
        if lease is None:
            raise errors.Conflict("No app lease is active for this device; take charge with a lease first")
        lease["expires_at"] = time.time() + lease["lease_s"]
        return JSONResponse({"in_charge": "app", "lease": svc.lease_info(device_id)})

    async def device_health(request: Request) -> Response:
        device_id = request.path_params["device_id"]
        svc.device(device_id)
        return JSONResponse({"health": await svc.watcher.check(device_id), "auto_fallback": svc.settings.auto_fallback,
                             "fallbacks": svc.watcher.fallbacks.get(device_id, [])})

    # ----- events -----
    async def events(ws: WebSocket) -> None:
        if not _token_ok(ws.query_params.get("token", "")) or not _host_ok(ws.headers.get("host", "")):
            await ws.close(code=4401)
            return
        await ws.accept()
        device_id = ws.query_params.get("device_id")
        topics = [t for t in (ws.query_params.get("topics") or ",".join(DEFAULT_TOPICS)).split(",") if t]
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=500)
        svc.listeners.add(queue)

        async def pump_device() -> None:
            if not device_id:
                return
            stream = svc.device(device_id).events(topics, monitor_events=False)
            try:
                async for event in stream:
                    queue.put_nowait({"source": event.source, "topic": event.topic, "device_id": event.device_id,
                                      "data": event.data, "correlation_id": event.correlation_id, "at_ms": event.at_ms})
            except errors.Open27Error as exc:
                failed = {"source": "open27", "topic": "connection.failed", "device_id": device_id,
                          "data": exc.to_dict(), "at_ms": int(time.time() * 1000)}
                svc.activity.record(failed)
                queue.put_nowait(failed)
            finally:
                await stream.close()

        pump = asyncio.create_task(pump_device())
        try:
            while True:
                getter = asyncio.create_task(queue.get())
                closer = asyncio.create_task(ws.receive())
                done, _ = await asyncio.wait({getter, closer}, return_when=asyncio.FIRST_COMPLETED)
                if closer in done:
                    getter.cancel()
                    message = closer.result()
                    if message.get("type") == "websocket.disconnect":
                        break
                    continue
                closer.cancel()
                await ws.send_text(json.dumps(getter.result(), default=str))
        except (WebSocketDisconnect, RuntimeError):
            pass
        finally:
            svc.listeners.discard(queue)
            pump.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await pump

    # ----- setup page -----
    async def index(request: Request) -> Response:
        html = (UI_DIR / "index.html").read_text(encoding="utf-8")
        client_host = request.client.host if request.client else ""
        if client_host in LOOPBACK:  # the token is only embedded for pages loaded on this computer
            meta = f'<meta name="open27-token" content="{svc.settings.token}">'
            html = html.replace("</head>", f"  {meta}\n</head>", 1)
        # The page itself is never cached; stamping the build on its script and styles makes browsers fetch new ones
        # after an update instead of running a cached copy against the new service.
        for asset in ("fonts.css", "theme.css", "app.js"):
            html = html.replace(f'"{asset}"', f'"{asset}?v={svc.build}"')
        return HTMLResponse(html, headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer",
                                           "X-Frame-Options": "DENY"})

    def _token_ok(given: str) -> bool:
        return bool(given) and hmac.compare_digest(given, svc.settings.token)

    def _host_ok(host_header: str) -> bool:
        if svc.lan:
            return True
        if host_header.startswith("["):  # [::1]:2727
            host = host_header[1:].split("]", 1)[0]
        else:
            host = host_header.split(":", 1)[0]
        return host.lower() in svc.allowed_hosts

    routes = [
        Route("/", index),
        Route("/index.html", index),
        Route("/v1/health", health),
        Route("/v1/service", guarded(service_info)),
        Route("/v1/settings", guarded(put_settings), methods=["GET", "PUT"]),
        Route("/v1/shutdown", guarded(shutdown), methods=["POST"]),
        Route("/v1/restart", guarded(restart), methods=["POST"]),
        Route("/v1/devices", guarded(list_devices)),
        Route("/v1/discover", guarded(discover_devices), methods=["POST"]),
        Route("/v1/probe", guarded(probe_device), methods=["POST"]),
        Route("/v1/pairing", guarded(start_pairing), methods=["POST"]),
        Route("/v1/pairing/{pairing_id}/confirm", guarded(confirm_pairing), methods=["POST"]),
        Route("/v1/pairing/{pairing_id}", guarded(cancel_pairing), methods=["DELETE"]),
        Route("/v1/devices/{device_id}", guarded(unpair), methods=["DELETE"]),
        Route("/v1/devices/{device_id}/online", guarded(device_online)),
        Route("/v1/log", guarded(activity_log)),
        Route("/v1/comms", guarded(comms), methods=["GET", "PUT", "DELETE"]),
        Route("/v1/capture", guarded(capture), methods=["GET", "PUT", "DELETE"]),
        Route("/v1/devices/{device_id}/history-cleanup/scan", guarded(history_cleanup_scan), methods=["POST"]),
        Route("/v1/devices/{device_id}/history-cleanup/apply", guarded(history_cleanup_apply), methods=["POST"]),
        Route("/v1/capture/review", guarded(capture_review), methods=["GET"]),
        Route("/v1/devices/{device_id}/setup", guarded(put_setup), methods=["PUT"]),
        Route("/v1/devices/{device_id}/provider/latest-error", guarded(provider_latest_error)),
        Route("/v1/devices/{device_id}/capabilities", guarded(capabilities)),
        Route("/v1/devices/{device_id}/commands", guarded(command), methods=["POST"]),
        Route("/v1/devices/{device_id}/checks", guarded(check_runs)),
        Route("/v1/devices/{device_id}/checks/{name}", guarded(check), methods=["POST"]),
        Route("/v1/devices/{device_id}/checks/{name}/options", guarded(check_choices)),
        Route("/v1/devices/{device_id}/confirmations", guarded(confirm), methods=["POST"]),
        Route("/v1/devices/{device_id}/provider", guarded(provider_status)),
        Route("/v1/devices/{device_id}/provider/catalog", guarded(provider_catalog)),
        Route("/v1/devices/{device_id}/prompt-settings", guarded(prompt_settings)),
        Route("/v1/devices/{device_id}/provider/profile", guarded(provider_profile), methods=["POST"]),
        Route("/v1/devices/{device_id}/provider/apply", guarded(provider_apply), methods=["POST"]),
        Route("/v1/devices/{device_id}/provider/restore", guarded(provider_restore), methods=["POST"]),
        Route("/v1/services", guarded(list_services)),
        Route("/v1/services", guarded(create_service), methods=["POST"]),
        Route("/v1/services/{service_id}", guarded(update_service), methods=["PUT"]),
        Route("/v1/services/{service_id}", guarded(delete_service), methods=["DELETE"]),        Route("/v1/devices/{device_id}/services/{service_id}/test", guarded(test_service), methods=["POST"]),
        Route("/v1/devices/{device_id}/routing", guarded(routing_status)),
        Route("/v1/devices/{device_id}/routing", guarded(routing_apply), methods=["POST"]),
        Route("/v1/devices/{device_id}/in-charge", guarded(set_in_charge), methods=["PUT"]),
        Route("/v1/devices/{device_id}/in-charge/heartbeat", guarded(heartbeat), methods=["POST"]),
        Route("/v1/devices/{device_id}/health", guarded(device_health)),
        Route("/v1/reachability", guarded(reachability), methods=["POST"]),
        Route("/v1/app-pairing/check", guarded(app_pairing_check), methods=["POST"]),
        Route("/v1/app-pairing", guarded(app_pairing_start), methods=["POST"]),
        Route("/v1/app-pairing/{pairing_id}", guarded(app_pairing_status)),
        Route("/v1/app-pairing/{pairing_id}", guarded(app_pairing_cancel), methods=["DELETE"]),
        Route("/v1/configurations", guarded(list_configurations)),
        Route("/v1/configurations", guarded(save_configuration), methods=["POST"]),
        Route("/v1/configurations/{config_id}", guarded(delete_configuration), methods=["DELETE"]),
        Route("/v1/autostart", guarded(get_autostart)),
        Route("/v1/autostart", guarded(put_autostart), methods=["PUT"]),
        WebSocketRoute("/v1/events", events),
        WebSocketRoute("/v1/comms/events", comms_live),
        Mount("/", StaticFiles(directory=UI_DIR), name="ui"),
    ]

    async def protect(request: Request, call_next):  # type: ignore[no-untyped-def]
        if not _host_ok(request.headers.get("host", "")):
            return JSONResponse({"error": {"kind": "unauthorized", "message": "Unexpected Host header"}}, status_code=421)
        path = request.url.path
        if path.startswith("/v1/") and path != "/v1/health":
            auth = request.headers.get("authorization", "")
            if not auth.startswith("Bearer ") or not _token_ok(auth[7:]):
                return JSONResponse({"error": {"kind": "unauthorized", "message": "Missing or wrong token"}}, status_code=401)
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        return response

    @contextlib.asynccontextmanager
    async def lifespan(app: Starlette):  # type: ignore[no-untyped-def]
        async def every(seconds: float, job: Callable[[], Awaitable[None]], first: float) -> None:
            await asyncio.sleep(first)
            while True:
                try:
                    await job()
                except Exception as exc:  # keep the loop alive whatever happens in one round
                    log.info("background job failed: %s", exc)
                await asyncio.sleep(seconds)
        async def log_cycle() -> None:
            # New activity log information (CODIE's error record) on the user's cycle; reads never overlap.
            await asyncio.sleep(3)
            while True:
                try:
                    await svc.watcher.check_errors_all()
                except Exception as exc:
                    log.info("log check failed: %s", exc)
                await asyncio.sleep(svc.settings.log_interval_s)

        tasks = [asyncio.create_task(every(2, svc.monitor_cycle, 0)),
                 asyncio.create_task(every(RELAY_REFRESH_S, svc.refresh_relays, 2)),
                 asyncio.create_task(every(HEALTH_CHECK_S, svc.watcher.check_all, 10)),
                 asyncio.create_task(every(LEASE_CHECK_S, svc.check_leases, LEASE_CHECK_S)),
                 asyncio.create_task(log_cycle())] if svc.maintain_relays else []
        if svc.maintain_relays:
            svc.publish({"source": "open27", "topic": "service.started", "device_id": None, "data": {},
                         "at_ms": int(time.time() * 1000)})
        yield
        for task in tasks:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        await svc.close()

    app = Starlette(routes=routes, middleware=[Middleware(BaseHTTPMiddleware, dispatch=protect)], lifespan=lifespan)
    app.state.service = svc
    return app


def serve(*, host: str = "127.0.0.1", port: int = 2727, lan: bool = False, service: Service | None = None,
          on_ready: Callable[[], None] | None = None, relaunch: bool | None = None) -> None:
    """Run the service until interrupted or stopped from the setup page. ``on_ready`` runs once it's listening.

    Restart (``POST /v1/restart``) stops this process and, once the port is free, starts a fresh detached copy
    with the same port and LAN setting. It's on by default for the real service; pass ``relaunch=False``
    (the default when a custom ``service`` is given, as in tests and the simulator) to turn it off.
    """
    import threading

    import uvicorn

    from ..launcher import spawn_service

    if lan and host == "127.0.0.1":
        host = "0.0.0.0"
    svc = service or Service(lan=lan, bind=host, port=port)
    svc.maintain_relays = True
    server = uvicorn.Server(uvicorn.Config(create_app(svc), host=host, port=port, log_level="warning"))
    svc.stop = lambda: setattr(server, "should_exit", True)
    if relaunch if relaunch is not None else service is None:
        def request_restart() -> None:
            svc.restart_requested = True
            server.should_exit = True
        svc.restart = request_restart
    if on_ready is not None:
        def wait_then_call() -> None:
            while not server.started and not server.should_exit:
                time.sleep(0.05)
            if server.started:
                on_ready()
        threading.Thread(target=wait_then_call, daemon=True).start()
    server.run()
    if svc.restart_requested:  # the port is released once run() returns
        spawn_service(port, lan=svc.lan)
