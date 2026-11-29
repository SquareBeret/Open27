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
* API keys are passed to the device once and never stored, logged or returned.
* A busy device (an active conversation, HTTP 409) is retried for a short
  while, then reported as :class:`DeviceBusy`.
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

AI = "/data/user/ai"
CAPABILITIES = ("llm", "vlm", "asr", "tts")
ROUTE_FIELDS = ("target_type", "profile_id", "api_format", "model", "voice", "options_json")
PROFILE_NAME = "Open27"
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


def catalog_choices(catalog: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The catalog reduced to what a setup form needs."""
    out = []
    for c in catalog:
        if c.get("status", "supported") != "supported":
            continue
        local = bool(c.get("editable_base_url"))
        out.append({"id": c.get("id"), "name": c.get("display_name") or c.get("id"),
                    "capabilities": [x for x in c.get("capabilities") or [] if x in CAPABILITIES],
                    "default_base_url": c.get("default_base_url") or "", "editable_base_url": local,
                    "key": "optional" if local else "required"})
    out.sort(key=lambda c: (not c["editable_base_url"], c["name"].lower()))
    return out


def unreachable_hint(base_url: str) -> str:
    host = base_url.split("//", 1)[-1].split("/", 1)[0].split(":", 1)[0]
    if host in ("localhost", "127.0.0.1", "::1", "0.0.0.0"):
        return ("CODIE can't use 'localhost': that means the device itself. Use this computer's network address "
                "(for example http://192.168.1.20:11434/v1).")
    return ("CODIE couldn't reach the server. Check that it listens on the network, not only on this computer "
            "(Ollama: set OLLAMA_HOST=0.0.0.0 and restart it), and that the firewall allows incoming connections to it.")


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

    async def status(self) -> dict[str, Any]:
        """Backend, architecture, where each capability goes, and the profiles on the device."""
        backend = await self._get("/backend") or {}
        profiles = {p["id"]: p for p in await self.profiles()}
        routes = []
        for r in await self._get("/capability-routes") or []:
            if r.get("capability") not in CAPABILITIES:
                continue
            p = profiles.get(r.get("profile_id") or "")
            routes.append({"capability": r["capability"], "target": r.get("target_type") or "company_cloud",
                           "profile_id": r.get("profile_id") or None, "provider": p["provider_id"] if p else None,
                           "base_url": p["base_url"] if p else None, "model": r.get("model") or None})
        cloud = [r["capability"] for r in routes if r["target"] == "company_cloud"]
        return {"backend": backend.get("backend"), "architecture": backend.get("architecture"),
                "busy": not backend.get("can_switch_now", True), "routes": routes,
                "profiles": list(profiles.values()), "uses_code27_cloud": cloud, "applied": self.applied()}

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
        if backend:
            await self._retry(lambda: self.client.post(f"{AI}/backend/switch", json={"backend": backend}))
        return await self.status()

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
