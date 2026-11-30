# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
#
# Copyright (c) 2026 Square Beret

"""Set the device up to think with a model you choose, and put it back.

The device routes each capability (``llm``, ``vlm``, ``asr``, ``tts``)
separately, either to CODE27's cloud or to a *provider profile* stored on the
device (a provider id, a base URL and a write-only API key). Tested on real
hardware: routing only ``llm`` works with the backend left on ``cloud``, and
speech recognition and the voice can stay on CODE27's cloud.

Safety rules:

* Before the first change, the current backend, architecture, routes and
  profile list are written to a backup file (atomic write), so a crash can't
  lose them. Later changes keep the original backup.
* ``restore()`` puts the backup back exactly: backend, architecture, every
  changed route, and deletes profiles created since the backup.
* API keys are never logged or returned. Keys for saved services live in the
  :class:`~open27.provider.services.ServiceStore` and are sent only to the
  device; the older single-profile flow passes a key through once.
* A busy device (an active conversation, HTTP 409) is retried for a short
  while, then reported as :class:`DeviceBusy`.

Per-job routing (:meth:`ProviderSetup.apply_routes`): each job goes to CODE27's
cloud or to a saved service with its own model. Only services in use get a
profile on the device; Open27's own profiles that no job uses any more are
removed. Profiles the user created on the device are never touched.
"""

from __future__ import annotations

import asyncio
import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable, Iterable, TypeVar

from ..credentials import default_config_dir
from ..transport import errors
from ..transport.client import DeviceClient
from .services import ServiceStore, is_local_address

AI = "/data/user/ai"
CAPABILITIES = ("llm", "vlm", "asr", "tts")
ROUTE_FIELDS = ("target_type", "profile_id", "api_format", "model", "voice", "options_json")
PROFILE_NAME = "Open27"
CLOUD_ROUTE = {"target_type": "company_cloud", "profile_id": "", "api_format": "", "model": "", "voice": ""}
T = TypeVar("T")


@dataclass
class TestResult:
    """Outcome of the device's own connection test for a profile."""

    ok: bool
    models: list[str] = field(default_factory=list)
    capabilities: dict[str, str] = field(default_factory=dict)
    error: str | None = None
    hint: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {"ok": self.ok, "models": self.models, "capabilities": self.capabilities, "error": self.error, "hint": self.hint}


def _public_profile(p: dict[str, Any]) -> dict[str, Any]:
    """A profile without anything secret (the device never returns keys, but be strict)."""
    keep = ("id", "provider_id", "display_name", "base_url", "capabilities", "enabled", "credential_status", "has_credential")
    return {k: p.get(k) for k in keep}


def address_toward(device_host: str) -> str | None:
    """This computer's address on the network the device is on (what to type instead of localhost)."""
    import socket

    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect((device_host, 9))  # UDP connect sends nothing; it just picks the outgoing interface
            return s.getsockname()[0]
    except OSError:
        return None


LOCAL_SERVER = "custom_openai_compatible"  # the provider type for Ollama, LM Studio, llama.cpp and the host's own app
NO_KEY_PLACEHOLDER = "open27-no-key"  # sent for local servers without a key; they ignore it


def with_api_path(base_url: str) -> str:
    """A local server's address with ``/v1`` added when it has no path (CODIE asks for ``<address>/models``)."""
    from urllib.parse import urlsplit, urlunsplit

    url = (base_url or "").strip().rstrip("/")
    parts = urlsplit(url if "//" in url else "http://" + url)
    if not url or parts.path not in ("", "/"):
        return url
    return urlunsplit((parts.scheme, parts.netloc, "/v1", "", ""))


def catalog_choices(catalog: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The catalog reduced to what a setup form needs.

    Only the generic OpenAI-compatible type is a "server on your network"
    (``local_server``) and it always comes first. Other providers can have an
    editable address too (the device lets Qwen change region, for example), but
    they're still that provider's API and still need its key.
    """
    out = []
    for c in catalog:
        if c.get("status", "supported") != "supported":
            continue
        local = c.get("id") == LOCAL_SERVER
        out.append({"id": c.get("id"), "name": c.get("display_name") or c.get("id"),
                    "capabilities": [x for x in c.get("capabilities") or [] if x in CAPABILITIES],
                    "default_base_url": c.get("default_base_url") or "", "editable_base_url": bool(c.get("editable_base_url")),
                    "local_server": local, "key": "optional" if local else "required"})
    out.sort(key=lambda c: (not c["local_server"], c["name"].lower()))
    return out


def unreachable_hint(base_url: str) -> str:
    host = base_url.split("//", 1)[-1].split("/", 1)[0].split(":", 1)[0]
    if host in ("localhost", "127.0.0.1", "::1", "0.0.0.0"):
        return ("CODIE can't use 'localhost': that means the device itself. Use this computer's network address "
                "(for example http://192.168.1.20:11434/v1).")
    return ("CODIE couldn't reach the server. If it only listens on this computer (Ollama and LM Studio do by default), "
            "edit the service and turn on 'Reach it through Open27'. Otherwise check that the server is running and that "
            "the firewall allows incoming connections to it.")


def privacy(routes: list[dict[str, Any]], catalog: list[dict[str, Any]], backend: str | None = None) -> dict[str, Any]:
    """Where each job goes: ``code27`` (CODE27's cloud), ``local`` (this network) or ``outside`` (another service).

    ``level`` is ``private`` when all four jobs stay on this network, ``code27``
    when all four use CODE27's cloud, and ``partial`` otherwise. Inferred from
    addresses only: it says nothing about the device's own background
    connections, which haven't been measured.

    With the device's backend on ``cloud``, spoken conversation keeps running
    through CODE27's cloud even when a job is routed to a provider (seen on
    hardware: CODIE only checked the provider's model list), so those jobs
    count as ``code27``.
    """
    defaults = {c.get("id"): c.get("default_base_url") or "" for c in catalog}
    jobs = {}
    for r in routes:
        if r["target"] != "provider" or backend == "cloud":
            jobs[r["capability"]] = "code27"
        else:
            url = r.get("base_url") or defaults.get(r.get("provider"), "")
            jobs[r["capability"]] = "local" if is_local_address(url) else "outside"
    values = [jobs.get(c, "code27") for c in CAPABILITIES]
    level = "private" if all(v == "local" for v in values) else "code27" if all(v == "code27" for v in values) else "partial"
    return {"level": level, "jobs": jobs}


class ProviderSetup:
    """Provider profiles, capability routes and backend for one device, with backup and restore."""

    def __init__(
        self,
        client: DeviceClient,
        *,
        backup_dir: str | os.PathLike[str] | None = None,
        busy_retries: int = 10,
        busy_delay: float = 2.0,
    ) -> None:
        self.client = client
        device = client.credentials.device_id if client.credentials else f"{client.host}-{client.port}"
        self.device_key = device
        self.backup_path = Path(backup_dir or default_config_dir()) / f"provider-backup-{device}.json"
        self.busy_retries = busy_retries
        self.busy_delay = busy_delay

    # ----- helpers ---------------------------------------------------------
    async def _retry(self, call: Callable[[], Awaitable[T]]) -> T:
        for attempt in range(self.busy_retries + 1):
            try:
                return await call()
            except (errors.DeviceBusy, errors.Conflict):  # the spec: an active conversation blocks AI config with 409
                if attempt == self.busy_retries:
                    raise errors.DeviceBusy("CODIE is busy (probably in a conversation). Try again when she's idle.",
                                            code="DEVICE_BUSY", retryable=True)
                await asyncio.sleep(self.busy_delay)
        raise AssertionError("unreachable")

    async def _get(self, path: str) -> Any:
        return (await self.client.get(AI + path)).data

    async def _snapshot(self) -> dict[str, Any]:
        backend = await self._get("/backend") or {}
        return {
            "backend": backend.get("backend", "cloud"),
            "architecture": backend.get("architecture", "chained"),
            "routes": await self._get("/capability-routes") or [],
            "profile_ids": [p.get("id") for p in (await self._get("/provider-profiles") or [])],
        }

    def applied(self) -> bool:
        """True while a backup is waiting to be restored."""
        return self.backup_path.exists()

    def _load_backup(self) -> dict[str, Any]:
        return json.loads(self.backup_path.read_text(encoding="utf-8"))

    async def _ensure_backup(self) -> dict[str, Any]:
        if self.applied():
            return self._load_backup()
        snap = await self._snapshot()
        self.backup_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.backup_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(snap, indent=2), encoding="utf-8")
        os.replace(tmp, self.backup_path)
        return snap

    # ----- reads -------------------------------------------------------------
    async def catalog(self) -> list[dict[str, Any]]:
        """Providers the device supports, with their capabilities and API formats."""
        return await self._get("/providers/catalog") or []

    async def profiles(self) -> list[dict[str, Any]]:
        return [_public_profile(p) for p in await self._get("/provider-profiles") or []]

    async def status(self, services: ServiceStore | None = None) -> dict[str, Any]:
        """Backend, architecture, where each capability goes, and the profiles on the device.

        With ``services``, each route also names the saved service it uses, and a
        ``privacy`` summary says which jobs stay on this network.
        """
        backend = await self._get("/backend") or {}
        profiles = {p["id"]: p for p in await self.profiles()}
        by_profile: dict[str, dict[str, Any]] = {}
        if services is not None:
            saved = {s["id"]: s for s in services.list()}
            by_profile = {pid: saved[sid] for sid, pid in services.profiles_for(self.device_key).items() if sid in saved}
        routes = []
        for r in await self._get("/capability-routes") or []:
            if r.get("capability") not in CAPABILITIES:
                continue
            p = profiles.get(r.get("profile_id") or "")
            route = {"capability": r["capability"], "target": r.get("target_type") or "company_cloud",
                     "profile_id": r.get("profile_id") or None, "provider": p["provider_id"] if p else None,
                     "base_url": p["base_url"] if p else None, "model": r.get("model") or None}
            if services is not None:
                s = by_profile.get(r.get("profile_id") or "")
                route.update({"service_id": s["id"] if s else None, "service_name": s["name"] if s else None,
                              "is_app": bool(s and s.get("is_app")), "relay": bool(s and s.get("relay")),
                              "voice": r.get("voice") or None})
            routes.append(route)
        cloud = [r["capability"] for r in routes if r["target"] == "company_cloud"]
        out = {"backend": backend.get("backend"), "architecture": backend.get("architecture"),
               "busy": not backend.get("can_switch_now", True), "routes": routes,
               "profiles": list(profiles.values()), "uses_code27_cloud": cloud, "applied": self.applied()}
        if services is not None:
            out["privacy"] = privacy(routes, await self.catalog(), backend.get("backend"))
        return out

    # ----- profile -----------------------------------------------------------
    async def save_profile(
        self,
        provider_id: str,
        *,
        base_url: str | None = None,
        api_key: str | None = None,
        capabilities: Iterable[str] = ("llm",),
        display_name: str = PROFILE_NAME,
        profile_id: str | None = None,
    ) -> dict[str, Any]:
        """Create a profile (or update ``profile_id``, or Open27's existing one for this provider).

        The key goes to the device only.
        """
        await self._ensure_backup()
        if not profile_id:
            profile_id = next((p["id"] for p in await self.profiles()
                               if p.get("display_name") == display_name and p.get("provider_id") == provider_id), None)
        body: dict[str, Any] = {"display_name": display_name, "capabilities": list(capabilities), "enabled": True}
        if base_url:
            body["base_url"] = base_url.rstrip("/")
        if not api_key and provider_id == LOCAL_SERVER and not profile_id:
            api_key = NO_KEY_PLACEHOLDER  # CODIE requires a credential; local servers ignore it
        if api_key:
            body["api_key"] = api_key
        if profile_id:
            data = await self._retry(lambda: self.client.put(f"{AI}/provider-profiles/{profile_id}", json=body))
        else:
            body["provider_id"] = provider_id
            data = await self._retry(lambda: self.client.post(f"{AI}/provider-profiles", json=body))
        return _public_profile(data.data or {})

    async def test_profile(self, profile_id: str) -> TestResult:
        """Run the device's own connection test: reachability is checked from CODIE's side."""
        base_url = next((p.get("base_url") or "" for p in await self.profiles() if p["id"] == profile_id), "")
        try:
            data = (await self._retry(lambda: self.client.post(f"{AI}/provider-profiles/{profile_id}/test", timeout=60))).data or {}
        except (errors.DeviceBusy, errors.Conflict):
            raise
        except errors.Open27Error as exc:
            detail = ""
            try:
                latest = await self._get("/provider-errors/latest") or {}
                if latest.get("profile_id") == profile_id:
                    detail = latest.get("message") or ""
                    if latest.get("code") == "NETWORK_ERROR":
                        return TestResult(False, error=detail or exc.message, hint=unreachable_hint(base_url))
            except errors.Open27Error:
                pass
            return TestResult(False, error=detail or exc.message,
                              hint="Check the address, and the API key if the service needs one.")
        probe = data.get("probe") or {}
        caps = probe.get("capabilities") or {}
        return TestResult(probe.get("status") == "available", models=list(probe.get("models") or []), capabilities=caps,
                          error=None if probe.get("status") == "available" else f"status: {probe.get('status')}")

    async def delete_profile(self, profile_id: str) -> None:
        await self._retry(lambda: self.client.delete(f"{AI}/provider-profiles/{profile_id}"))

    # ----- apply / restore -----------------------------------------------------
    async def _api_format(self, profile_id: str, capability: str) -> str:
        provider = next((p.get("provider_id") for p in await self.profiles() if p["id"] == profile_id), "")
        entry = next((c for c in await self.catalog() if c.get("id") == provider), {})
        formats = (entry.get("capability_formats") or {}).get(capability) or []
        # Local OpenAI-compatible servers (Ollama, LM Studio, llama.cpp) speak chat completions;
        # the newer responses format is often missing.
        if provider == "custom_openai_compatible" and "openai_chat_completions" in formats:
            return "openai_chat_completions"
        return (entry.get("default_api_formats") or {}).get(capability) or (formats[0] if formats else "")

    async def apply(
        self,
        profile_id: str,
        model: str,
        *,
        capabilities: Iterable[str] = ("llm",),
        voice: str = "",
        backend: str | None = None,
    ) -> dict[str, Any]:
        """Route ``capabilities`` to the profile (only ``llm`` by default). Backs up first."""
        caps = list(capabilities)
        unknown = [c for c in caps if c not in CAPABILITIES]
        if unknown or not caps:
            raise errors.InvalidRequest(f"capabilities must be some of {', '.join(CAPABILITIES)}")
        await self._ensure_backup()
        for cap in caps:
            body = {"target_type": "provider", "profile_id": profile_id, "api_format": await self._api_format(profile_id, cap),
                    "model": model, "voice": voice if cap == "tts" else ""}
            await self._retry(lambda: self.client.put(f"{AI}/capability-routes/{cap}", json=body))
        await self._settle_backend(backend)
        return await self.status()

    # ----- saved services, routed per job -------------------------------------
    async def _supported(self, provider_id: str) -> list[str]:
        entry = next((c for c in await self.catalog() if c.get("id") == provider_id), None)
        if entry is None:
            raise errors.InvalidRequest(f"CODIE doesn't support the provider type {provider_id!r}")
        return [c for c in entry.get("capabilities") or [] if c in CAPABILITIES]

    async def sync_service(self, service_id: str, services: ServiceStore) -> str:
        """Create or update the device profile for a saved service; returns its profile id. Backs up first."""
        service = services.get(service_id)
        caps = await self._supported(service["provider_id"]) or ["llm"]
        known = services.profiles_for(self.device_key).get(service_id)
        on_device = {p["id"] for p in await self.profiles()}
        key = services.key(service_id)
        if not key and service["provider_id"] == LOCAL_SERVER:
            # CODIE refuses an OpenAI-compatible profile without a credential ("provider credential is missing"),
            # even though Ollama, LM Studio and llama.cpp ignore it. Send a placeholder they disregard.
            key = NO_KEY_PLACEHOLDER
        profile = await self.save_profile(
            service["provider_id"], base_url=self._device_url(service, services.device_base_url(service_id)), api_key=key,
            capabilities=caps, display_name=f"{PROFILE_NAME} · {service['name']}",
            profile_id=known if known in on_device else None)
        services.remember_profile(self.device_key, service_id, profile["id"])
        return profile["id"]

    @staticmethod
    def _device_url(service: dict[str, Any], url: str) -> str | None:
        if service["provider_id"] == LOCAL_SERVER and not service.get("is_app"):
            url = with_api_path(url)
        return url or None

    async def test_service(self, service_id: str, services: ServiceStore) -> TestResult:
        """Push the service to the device and run the device's own connection test."""
        return await self.test_profile(await self.sync_service(service_id, services))

    async def apply_routes(
        self,
        routes: dict[str, dict[str, Any]],
        services: ServiceStore,
        *,
        backend: str | None = None,
    ) -> dict[str, Any]:
        """Route each job given in ``routes``; jobs left out stay as they are. Backs up first.

        ``routes`` maps a job (``llm``, ``vlm``, ``asr``, ``tts``) to
        ``{"target": "cloud"}`` or ``{"target": "service", "service_id": ..., "model": ..., "voice": ...}``.
        """
        if not routes:
            raise errors.InvalidRequest("'routes' must name at least one job")
        plan: dict[str, dict[str, Any]] = {}
        for cap, r in routes.items():
            if cap not in CAPABILITIES:
                raise errors.InvalidRequest(f"jobs must be some of {', '.join(CAPABILITIES)}")
            r = r or {}
            target = r.get("target")
            if target == "cloud":
                plan[cap] = {"target": "cloud"}
            elif target == "service":
                sid = str(r.get("service_id") or "")
                service = services.get(sid)
                if cap not in await self._supported(service["provider_id"]):
                    raise errors.InvalidRequest(f"{service['name']} can't do the {cap} job")
                if not r.get("model"):
                    raise errors.InvalidRequest(f"Choose a model for the {cap} job")
                plan[cap] = {"target": "service", "service_id": sid, "model": str(r["model"]), "voice": str(r.get("voice") or "")}
            else:
                raise errors.InvalidRequest("each job's 'target' must be 'cloud' or 'service'")
        if backend not in (None, "cloud", "local_harness"):
            raise errors.InvalidRequest("'backend' must be cloud or local_harness")

        await self._ensure_backup()
        synced: dict[str, str] = {}
        for cap, p in plan.items():
            if p["target"] == "cloud":
                body = dict(CLOUD_ROUTE)
            else:
                sid = p["service_id"]
                if sid not in synced:
                    synced[sid] = await self.sync_service(sid, services)
                body = {"target_type": "provider", "profile_id": synced[sid],
                        "api_format": await self._api_format(synced[sid], cap),
                        "model": p["model"], "voice": p["voice"] if cap == "tts" else ""}
            await self._retry(lambda: self.client.put(f"{AI}/capability-routes/{cap}", json=body))
        await self._settle_backend(backend)
        await self.remove_unused(services)
        return await self.status(services)

    async def _settle_backend(self, backend: str | None) -> None:
        """Switch the backend if needed. Without an explicit choice: ``local_harness`` while any job goes to a
        provider (under ``cloud``, spoken conversation ignores provider routes), and the backed-up original
        once every job is back on CODE27's cloud."""
        if backend is None:
            routes = await self._get("/capability-routes") or []
            uses_provider = any(r.get("target_type") == "provider" for r in routes)
            backend = "local_harness" if uses_provider else self._load_backup().get("backend")
        current = (await self._get("/backend") or {}).get("backend")
        if backend and backend != current:
            await self._retry(lambda: self.client.post(f"{AI}/backend/switch", json={"backend": backend}))

    async def remove_unused(self, services: ServiceStore) -> list[str]:
        """Delete Open27's own device profiles that no route uses. Returns the deleted profile ids."""
        in_use = {r.get("profile_id") for r in await self._get("/capability-routes") or [] if r.get("target_type") == "provider"}
        on_device = {p["id"] for p in await self.profiles()}
        removed = []
        for pid in set(services.profiles_for(self.device_key).values()):
            if pid in in_use:
                continue
            if pid in on_device:
                await self.delete_profile(pid)
                removed.append(pid)
            services.forget_profile(self.device_key, pid)
        return removed

    async def latest_error(self) -> dict[str, Any]:
        """CODIE's most recent provider error (``profile_id``, ``code``, ``message``, ``occurred_at_ms``), or ``{}``.

        The device keeps it after later successes, so compare its time and profile before trusting it.
        """
        try:
            return await self._get("/provider-errors/latest") or {}
        except errors.Open27Error:
            return {}

    async def restore(self) -> bool:
        """Put the backup back exactly. Returns False if nothing was changed."""
        if not self.applied():
            return False
        before = self._load_backup()
        now = await self._snapshot()
        if now["backend"] != before["backend"]:
            await self._retry(lambda: self.client.post(f"{AI}/backend/switch", json={"backend": before["backend"]}))
        if now["architecture"] != before["architecture"]:
            await self._retry(lambda: self.client.post(f"{AI}/architecture", json={"architecture": before["architecture"]}))
        old = {r["capability"]: r for r in before["routes"]}
        for r in now["routes"]:
            o = old.get(r.get("capability"))
            if o and any(r.get(f) != o.get(f) for f in ROUTE_FIELDS):
                body = {f: o.get(f) or "" for f in ROUTE_FIELDS if f != "options_json"}
                if (o.get("options_json") or "{}") != "{}":
                    body["options_json"] = o["options_json"]
                await self._retry(lambda: self.client.put(f"{AI}/capability-routes/{r['capability']}", json=body))
        for pid in now["profile_ids"]:
            if pid not in before["profile_ids"]:
                await self.delete_profile(pid)
        self.backup_path.unlink()
        return True
