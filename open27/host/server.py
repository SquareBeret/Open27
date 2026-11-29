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
from ..diagnostics import CHECK_CAPABILITIES, run_check
from ..provider import CAPABILITIES, address_toward, catalog_choices
from ..settings import Settings
from ..transport import discovery, errors, pairing
from ..transport.client import DEFAULT_PORT, DeviceClient
from .api import DEFAULT_TOPICS, Device
from .schemas import CONTRACT_VERSION

UI_DIR = Path(__file__).resolve().parent.parent / "setup_ui"
LOOPBACK = {"127.0.0.1", "::1", "localhost"}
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
        device_factory: Callable[[DeviceCredentials], Device] | None = None,
        client_factory: Callable[[str, int], DeviceClient] | None = None,
        discover: Callable[[], Awaitable[list[discovery.DiscoveredDevice]]] | None = None,
        lan: bool = False,
        bind: str = "127.0.0.1",
        port: int = 2727,
        allowed_hosts: set[str] | None = None,
    ) -> None:
        self.allowed_hosts = set(allowed_hosts or LOOPBACK)
        self.store = store or CredentialStore()
        self.settings = settings or Settings()
        self.device_factory = device_factory or (lambda creds: Device(creds))
        self.client_factory = client_factory or (lambda host, port: DeviceClient(host, port))
        self.discover = discover or (lambda: discovery.discover(timeout=3.0))
        self.lan, self.bind, self.port = lan, bind, port
        self.devices: dict[str, Device] = {}
        self.pairings: dict[str, _Pairing] = {}
        self.stop: Callable[[], None] | None = None  # set by serve(); lets the setup page stop the service
        self.listeners: set[asyncio.Queue[dict[str, Any]]] = set()

    def device(self, device_id: str) -> Device:
        if device_id not in self.devices:
            creds = self.store.get(device_id)
            if creds is None:
                raise errors.Unsupported(f"No paired device {device_id}")
            self.devices[device_id] = self.device_factory(creds)
        return self.devices[device_id]

    async def forget(self, device_id: str) -> None:
        device = self.devices.pop(device_id, None)
        if device:
            await device.close()

    def publish(self, event: dict[str, Any]) -> None:
        for queue in list(self.listeners):
            with contextlib.suppress(asyncio.QueueFull):
                queue.put_nowait(event)

    async def close(self) -> None:
        for device_id in list(self.devices):
            await self.forget(device_id)
        for p in self.pairings.values():
            await p.client.aclose()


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
    async def health(request: Request) -> Response:
        return JSONResponse({"ok": True, "version": __version__, "contract": CONTRACT_VERSION})

    async def service_info(request: Request) -> Response:
        return JSONResponse({"version": __version__, "contract": CONTRACT_VERSION, "mode": svc.settings.mode,
                             "address": f"http://{svc.bind}:{svc.port}", "lan": svc.lan,
                             "token_hint": svc.settings.token[:7] + "…" + svc.settings.token[-4:]})

    async def shutdown(request: Request) -> Response:
        if svc.stop is None:
            raise errors.Unsupported("This service can't be stopped from here")
        asyncio.get_running_loop().call_later(0.3, svc.stop)  # reply first, then stop
        return JSONResponse({"stopping": True})

    async def put_settings(request: Request) -> Response:
        body = await _json(request)
        if "mode" in body:
            try:
                svc.settings.mode = body["mode"]
            except ValueError as exc:
                raise errors.InvalidRequest(str(exc))
        return JSONResponse({"mode": svc.settings.mode})

    # ----- devices and pairing -----
    async def list_devices(request: Request) -> Response:
        out = []
        for creds in svc.store.list():
            out.append(_device_info(creds, await svc.device(creds.device_id).online()))
        return JSONResponse({"devices": out})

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
        return JSONResponse({"removed": pairing.unpair(svc.store, device_id)})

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
        result = await device.command(body["command"], params, correlation_id=body.get("correlation_id"))
        svc.publish({"source": "open27", "topic": "command.result", "device_id": device.device_id,
                     "correlation_id": result.correlation_id,
                     "data": {"command": body["command"], "state": result.state, "error": result.error},
                     "at_ms": int(time.time() * 1000)})
        return JSONResponse(result.to_dict())

    async def check(request: Request) -> Response:
        device = svc.device(request.path_params["device_id"])
        result = await run_check(device, request.path_params["name"])
        svc.publish({"source": "open27", "topic": "command.result", "device_id": device.device_id,
                     "correlation_id": result.correlation_id,
                     "data": {"command": "check." + request.path_params["name"], "state": result.state, "error": result.error},
                     "at_ms": int(time.time() * 1000)})
        return JSONResponse({**result.to_dict(), "confirms": CHECK_CAPABILITIES.get(request.path_params["name"], [])})

    # ----- your own AI model -----
    def _publish_provider(device: Device, action: str, status: dict[str, Any]) -> None:
        svc.publish({"source": "open27", "topic": "provider." + action, "device_id": device.device_id,
                     "data": status, "at_ms": int(time.time() * 1000)})

    async def provider_status(request: Request) -> Response:
        return JSONResponse(await svc.device(request.path_params["device_id"]).provider.status())

    async def provider_catalog(request: Request) -> Response:
        device = svc.device(request.path_params["device_id"])
        return JSONResponse({"providers": catalog_choices(await device.provider.catalog()),
                             "this_computer": address_toward(device.credentials.host)})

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
        status = await device.provider.status()
        _publish_provider(device, "restored", status)
        return JSONResponse({"restored": restored, **status})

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
            stream = svc.device(device_id).events(topics)
            try:
                async for event in stream:
                    queue.put_nowait({"source": event.source, "topic": event.topic, "device_id": event.device_id,
                                      "data": event.data, "correlation_id": event.correlation_id, "at_ms": event.at_ms})
            except errors.Open27Error as exc:
                queue.put_nowait({"source": "open27", "topic": "connection.failed", "device_id": device_id,
                                  "data": exc.to_dict(), "at_ms": int(time.time() * 1000)})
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
        Route("/v1/settings", guarded(put_settings), methods=["PUT"]),
        Route("/v1/shutdown", guarded(shutdown), methods=["POST"]),
        Route("/v1/devices", guarded(list_devices)),
        Route("/v1/discover", guarded(discover_devices), methods=["POST"]),
        Route("/v1/probe", guarded(probe_device), methods=["POST"]),
        Route("/v1/pairing", guarded(start_pairing), methods=["POST"]),
        Route("/v1/pairing/{pairing_id}/confirm", guarded(confirm_pairing), methods=["POST"]),
        Route("/v1/pairing/{pairing_id}", guarded(cancel_pairing), methods=["DELETE"]),
        Route("/v1/devices/{device_id}", guarded(unpair), methods=["DELETE"]),
        Route("/v1/devices/{device_id}/capabilities", guarded(capabilities)),
        Route("/v1/devices/{device_id}/commands", guarded(command), methods=["POST"]),
        Route("/v1/devices/{device_id}/checks/{name}", guarded(check), methods=["POST"]),
        Route("/v1/devices/{device_id}/confirmations", guarded(confirm), methods=["POST"]),
        Route("/v1/devices/{device_id}/provider", guarded(provider_status)),
        Route("/v1/devices/{device_id}/provider/catalog", guarded(provider_catalog)),
        Route("/v1/devices/{device_id}/provider/profile", guarded(provider_profile), methods=["POST"]),
        Route("/v1/devices/{device_id}/provider/apply", guarded(provider_apply), methods=["POST"]),
        Route("/v1/devices/{device_id}/provider/restore", guarded(provider_restore), methods=["POST"]),
        WebSocketRoute("/v1/events", events),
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
        yield
        await svc.close()

    app = Starlette(routes=routes, middleware=[Middleware(BaseHTTPMiddleware, dispatch=protect)], lifespan=lifespan)
    app.state.service = svc
    return app


def serve(*, host: str = "127.0.0.1", port: int = 2727, lan: bool = False, service: Service | None = None,
          on_ready: Callable[[], None] | None = None) -> None:
    """Run the service until interrupted or stopped from the setup page. ``on_ready`` runs once it's listening."""
    import threading

    import uvicorn

    if lan and host == "127.0.0.1":
        host = "0.0.0.0"
    svc = service or Service(lan=lan, bind=host, port=port)
    server = uvicorn.Server(uvicorn.Config(create_app(svc), host=host, port=port, log_level="warning"))
    svc.stop = lambda: setattr(server, "should_exit", True)
    if on_ready is not None:
        def wait_then_call() -> None:
            while not server.started and not server.should_exit:
                time.sleep(0.05)
            if server.started:
                on_ready()
        threading.Thread(target=wait_then_call, daemon=True).start()
    server.run()
