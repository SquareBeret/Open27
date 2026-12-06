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

Beyond the four jobs the device has a conversation *architecture* and more
routes (seen on hardware and in CODIE's own Lab > Providers page):

* ``chained`` (Speech Pipeline), ``realtime`` (Unified speech model) and
  ``live`` (Speech model + reasoning backend). Open27 edits routes only in
  ``chained``; the others are shown read-only.
* The *Memory* job (CODIE's "Maintenance Model": summaries, memories, diary)
  is the ``pipeline_llm`` route in ``chained`` (``realtime_llm`` and
  ``live_llm`` in the other modes). ``target_type=conversation`` means "same
  as Language", CODIE's default.
* Each route can carry options from the catalog's ``route_options``
  (``reasoning_effort``, ``max_output_tokens``, ``speed``, ``web_search``...).
  Every route write sends ``options_json`` explicitly, so options are kept or
  set on purpose, never lost by omission.
"""

from __future__ import annotations

import asyncio
import hashlib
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
MEMORY = "memory"
JOBS = CAPABILITIES + (MEMORY,)
ROUTE_FIELDS = ("target_type", "profile_id", "api_format", "model", "voice", "options_json")
PROFILE_NAME = "Open27"
CLOUD_ROUTE = {"target_type": "company_cloud", "profile_id": "", "api_format": "", "model": "", "voice": "", "options_json": "{}"}
LANGUAGE_ROUTE = {"target_type": "conversation", "profile_id": "", "api_format": "", "model": "", "voice": "", "options_json": "{}"}
EDITABLE_ARCHITECTURE = "chained"
ARCHITECTURE_NAMES = {"chained": "Speech Pipeline", "realtime": "Unified speech model", "live": "Speech model + reasoning backend"}
MEMORY_ROUTES = {"chained": "pipeline_llm", "realtime": "realtime_llm", "live": "live_llm"}  # CODIE's "Maintenance Model"
OPTION_CAPABILITY = {MEMORY: "llm"}
# Thinking depth "off": CODIE's catalog has no such choice, so for a service behind Open27's relay it is kept on the
# service per job (``job_settings[job].thinking_off``) and the relay sends ``reasoning_effort: "none"`` with that
# job's chat requests instead (conversation requests for ``llm``, forced-tool requests for ``memory``).
THINKING_OFF = "off"
THINKING_JOBS = ("llm", MEMORY)  # catalog route_options and formats for Memory are the language model's
T = TypeVar("T")


def native_capability(job: str, architecture: str = EDITABLE_ARCHITECTURE) -> str:
    """The device route a job is stored in (Memory moves with the architecture)."""
    return MEMORY_ROUTES.get(architecture, "pipeline_llm") if job == MEMORY else job


def chosen_format(entry: dict[str, Any], capability: str) -> str:
    """The API format Open27 uses for a provider type and job.

    Local OpenAI-compatible servers (Ollama, LM Studio, llama.cpp) speak chat completions; the newer responses
    format is often missing, so it's preferred there.
    """
    capability = OPTION_CAPABILITY.get(capability, capability)
    formats = (entry.get("capability_formats") or {}).get(capability) or []
    if entry.get("id") == LOCAL_SERVER and "openai_chat_completions" in formats:
        return "openai_chat_completions"
    return (entry.get("default_api_formats") or {}).get(capability) or (formats[0] if formats else "")


def route_controls(entry: dict[str, Any], capability: str, api_format: str) -> list[dict[str, Any]]:
    """The options the catalog offers for one provider type, job and API format (``key`` plus its limits)."""
    capability = OPTION_CAPABILITY.get(capability, capability)
    out = []
    for o in entry.get("route_options") or []:
        if o.get("capability") != capability or (o.get("api_formats") and api_format not in o["api_formats"]):
            continue
        control = {"key": o.get("key"), "value_type": o.get("value_type") or ("string" if o.get("choices") else "number")}
        for k in ("choices", "min", "max"):
            if o.get(k) is not None:
                control[k] = o[k]
        out.append(control)
    return out


def parse_options(options_json: str | None) -> dict[str, Any]:
    try:
        value = json.loads(options_json or "{}")
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def validate_options(options: Any, controls: list[dict[str, Any]], job: str) -> dict[str, Any]:
    """Check route options against the catalog's controls. ``None`` values are dropped (unset)."""
    if options is None:
        return {}
    if not isinstance(options, dict):
        raise errors.InvalidRequest(f"options for the {job} job must be an object")
    by_key = {c["key"]: c for c in controls}
    clean: dict[str, Any] = {}
    for key, value in options.items():
        if value is None or value == "":
            continue
        control = by_key.get(key)
        if control is None:
            raise errors.InvalidRequest(f"'{key}' isn't available for the {job} job with this service")
        if control.get("choices"):
            if value not in control["choices"]:
                raise errors.InvalidRequest(f"'{key}' must be one of: {', '.join(map(str, control['choices']))}")
        elif control.get("value_type") == "boolean":
            if not isinstance(value, bool):
                raise errors.InvalidRequest(f"'{key}' must be true or false")
        else:
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise errors.InvalidRequest(f"'{key}' must be a number")
            if key == "max_output_tokens":
                if value != int(value):
                    raise errors.InvalidRequest("'max_output_tokens' must be a whole number")
                value = int(value)
            if control.get("min") is not None and value < control["min"]:
                raise errors.InvalidRequest(f"'{key}' must be at least {control['min']}")
            if control.get("max") is not None and value > control["max"]:
                raise errors.InvalidRequest(f"'{key}' must be at most {control['max']}")
        clean[key] = value
    return clean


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
        caps = [x for x in c.get("capabilities") or [] if x in CAPABILITIES]
        jobs = caps + ([MEMORY] if "llm" in caps else [])
        out.append({"id": c.get("id"), "name": c.get("display_name") or c.get("id"),
                    "capabilities": caps,
                    "default_base_url": c.get("default_base_url") or "", "editable_base_url": bool(c.get("editable_base_url")),
                    "local_server": local, "key": "optional" if local else "required",
                    # per job: the options a route to this provider type can carry (with the format Open27 uses)
                    "controls": {j: route_controls(c, j, chosen_format(c, j)) for j in jobs}})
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
    """Where each job goes: ``code27`` (CODE27's cloud), ``local`` (this network), ``outside`` (another
    service) or ``app`` (the user's own app).

    A job routed to the app is the app's to handle: relayed to the app's own
    service for that job while CODIE orchestrates, or taken into the app's own
    thinking while the app orchestrates. Either way the app knows where it goes;
    Open27 doesn't look past it.

    ``level`` is ``private`` when every job stays on this network, ``app``
    when none leaves for CODE27's cloud or an outside service and at least one
    goes to the app, ``code27`` when all use CODE27's cloud, and ``partial``
    otherwise. Inferred from addresses. It says nothing about the device's own
    background connections, which haven't been measured.

    Memory (summaries, memories, diary) counts as a job when the device has
    its route. "Same as Language" (``target`` ``conversation``) takes
    Language's place.

    With the device's backend on ``cloud``, spoken conversation keeps running
    through CODE27's cloud even when a job is routed to a provider (seen on
    hardware: CODIE only checked the provider's model list), so those jobs
    count as ``code27``.
    """
    defaults = {c.get("id"): c.get("default_base_url") or "" for c in catalog}
    jobs: dict[str, str] = {}
    memory = None
    for r in routes:
        if r["capability"] == MEMORY:
            memory = r
            continue
        jobs[r["capability"]] = _where(r, defaults, backend)
    counted = list(CAPABILITIES)
    if memory is not None:
        jobs[MEMORY] = jobs.get("llm", "code27") if memory["target"] == "conversation" else _where(memory, defaults, backend)
        counted.append(MEMORY)
    values = [jobs.get(c, "code27") for c in counted]
    if all(v == "local" for v in values):
        level = "private"
    elif all(v in ("local", "app") for v in values):
        level = "app"
    elif all(v == "code27" for v in values):
        level = "code27"
    else:
        level = "partial"
    return {"level": level, "jobs": jobs, "background_connections": "not_controlled"}


def _where(r: dict[str, Any], defaults: dict[str, str], backend: str | None) -> str:
    if r["target"] != "provider" or backend == "cloud":
        return "code27"
    if r.get("is_app"):
        return "app"
    url = r.get("base_url") or defaults.get(r.get("provider"), "")
    return "local" if is_local_address(url) else "outside"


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
        architecture = backend.get("architecture") or EDITABLE_ARCHITECTURE
        profiles = {p["id"]: p for p in await self.profiles()}
        catalog = {c.get("id"): c for c in await self.catalog()}
        by_profile: dict[str, dict[str, Any]] = {}
        if services is not None:
            saved = {s["id"]: s for s in services.list()}
            by_profile = {pid: saved[sid] for sid, pid in services.profiles_for(self.device_key).items() if sid in saved}
        raw = await self._get("/capability-routes") or []
        by_cap = {r.get("capability"): r for r in raw}
        memory_cap = native_capability(MEMORY, architecture)

        def describe(job: str, r: dict[str, Any]) -> dict[str, Any]:
            p = profiles.get(r.get("profile_id") or "")
            target = r.get("target_type") or "company_cloud"
            route = {"capability": job, "native": r.get("capability"), "target": target,
                     "profile_id": r.get("profile_id") or None, "provider": p["provider_id"] if p else None,
                     "base_url": p["base_url"] if p else None, "model": r.get("model") or None,
                     "api_format": r.get("api_format") or None, "options": parse_options(r.get("options_json"))}
            entry = catalog.get(p["provider_id"]) if p else None
            route["controls"] = route_controls(entry, job, r.get("api_format") or "") if entry and target == "provider" else []
            if services is not None:
                s = by_profile.get(r.get("profile_id") or "")
                route.update({"service_id": s["id"] if s else None, "service_name": s["name"] if s else None,
                              "is_app": bool(s and s.get("is_app")), "relay": bool(s and s.get("relay")),
                              "voice": r.get("voice") or None})
                if s and s.get("relay") and job in THINKING_JOBS and target == "provider":
                    for c in route["controls"]:
                        if c["key"] == "reasoning_effort" and c.get("choices") and THINKING_OFF not in c["choices"]:
                            c["choices"] = [THINKING_OFF, *c["choices"]]
                    if ((s.get("job_settings") or {}).get(job) or {}).get("thinking_off"):
                        route["options"]["reasoning_effort"] = THINKING_OFF
            return route

        routes = [describe(cap, by_cap[cap]) for cap in CAPABILITIES if cap in by_cap]
        if memory_cap in by_cap:
            routes.append(describe(MEMORY, by_cap[memory_cap]))
        targets = {r["capability"]: r["target"] for r in routes}
        effective = {job: (targets.get("llm") if t == "conversation" else t) for job, t in targets.items()}
        cloud = [job for job, t in effective.items() if t == "company_cloud"]
        native = [{"capability": r.get("capability"), "target": r.get("target_type") or "company_cloud",
                   "model": r.get("model") or None, "api_format": r.get("api_format") or None,
                   "options": parse_options(r.get("options_json"))} for r in raw]
        out = {"backend": backend.get("backend"), "architecture": architecture,
               "architecture_name": ARCHITECTURE_NAMES.get(architecture, architecture),
               "editable": architecture == EDITABLE_ARCHITECTURE,
               "busy": not backend.get("can_switch_now", True), "routes": routes, "native_routes": native,
               # Under CODIE's cloud backend spoken conversation ignores provider routes (HARDWARE_CHECKS stage 4),
               # so jobs pointed at a service aren't really using it. Set outside Open27 (CODIE or her Lab page).
               "local_harness_ready": backend.get("local_harness_ready", True),
               "local_harness_block_key": backend.get("local_harness_block_key") or "",
               "services_ignored": any(r["target"] == "provider" for r in routes) and (
                   backend.get("backend") == "cloud" or backend.get("local_harness_ready") is False),
               "services_ignored_reason": ("cloud_backend" if backend.get("backend") == "cloud"
                                           else backend.get("local_harness_block_key") or "not_ready"),
               "profiles": list(profiles.values()), "uses_code27_cloud": cloud, "applied": self.applied()}
        if services is not None:
            out["privacy"] = privacy(routes, list(catalog.values()), backend.get("backend"))
        return out

    async def prompt_settings(self) -> dict[str, Any]:
        """CODIE's global system prompt (sent to non-CODE27 models) and which sections she builds into requests.

        Read-only: Open27 never changes these (persona settings belong to CODIE's own page or the host app).
        """
        prompt = await self._get("/system-prompt") or {}
        sections = await self._get("/prompt-settings") or {}
        return {"system_prompt": prompt.get("system_prompt") or "",
                "sections": {k: bool(v) for k, v in sections.items()} if isinstance(sections, dict) else {}}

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
        return chosen_format(entry, capability)

    async def _require_editable(self) -> str:
        """Refuse before any write when CODIE isn't in the Speech Pipeline (the only mode Open27 edits)."""
        architecture = (await self._get("/backend") or {}).get("architecture") or EDITABLE_ARCHITECTURE
        if architecture != EDITABLE_ARCHITECTURE:
            name = ARCHITECTURE_NAMES.get(architecture, architecture)
            raise errors.InvalidRequest(
                f"CODIE's conversation mode is '{name}'. Open27 changes jobs only in the Speech Pipeline mode, so nothing "
                "was changed. Switch the mode back on CODIE's own page (Lab > Providers) to manage the jobs here.")
        return architecture

    @staticmethod
    def _keep_options(current: dict[str, Any] | None, body: dict[str, Any]) -> str:
        """Options to send when the caller didn't give any: the route's own when it stays on the same target."""
        if current and all((current.get(f) or "") == (body.get(f) or "") for f in ("target_type", "profile_id", "api_format")):
            return json.dumps(parse_options(current.get("options_json")), separators=(",", ":"))
        return "{}"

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
        await self._require_editable()
        await self._ensure_backup()
        current = {r.get("capability"): r for r in await self._get("/capability-routes") or []}
        for cap in caps:
            body = {"target_type": "provider", "profile_id": profile_id, "api_format": await self._api_format(profile_id, cap),
                    "model": model, "voice": voice if cap == "tts" else ""}
            body["options_json"] = self._keep_options(current.get(cap), body)
            await self._retry(lambda: self.client.put(f"{AI}/capability-routes/{cap}", json=body))
        await self._settle_backend(backend)
        return await self.status()

    # ----- saved services, routed per job -------------------------------------
    async def _supported(self, provider_id: str) -> list[str]:
        entry = next((c for c in await self.catalog() if c.get("id") == provider_id), None)
        if entry is None:
            raise errors.InvalidRequest(f"CODIE doesn't support the provider type {provider_id!r}")
        return [c for c in entry.get("capabilities") or [] if c in CAPABILITIES]

    async def sync_service(self, service_id: str, services: ServiceStore, *, verify: bool = True) -> str:
        """Create or update the device profile for a saved service; returns its profile id. Backs up first.

        Saving a profile with its key makes CODIE mark the credential ``untested``, and she won't run her local
        brain (``local_harness_ready`` false, ``AI_PROVIDER_CREDENTIAL_UNTESTED``) until her connection test
        passes. So an unchanged profile isn't saved again, and with ``verify`` an untested one is tested.
        """
        service = services.get(service_id)
        caps = await self._supported(service["provider_id"]) or ["llm"]
        known = services.profiles_for(self.device_key).get(service_id)
        on_device = {p["id"]: p for p in await self.profiles()}
        key = services.key(service_id)
        if not key and service["provider_id"] == LOCAL_SERVER:
            # CODIE refuses an OpenAI-compatible profile without a credential ("provider credential is missing"),
            # even though Ollama, LM Studio and llama.cpp ignore it. Send a placeholder they disregard.
            key = NO_KEY_PLACEHOLDER
        base_url = self._device_url(service, services.device_base_url(service_id))
        name = f"{PROFILE_NAME} · {service['name']}"
        sent = hashlib.sha256(json.dumps([service["provider_id"], base_url or "", name, sorted(caps), key or ""]).encode()).hexdigest()
        current = on_device.get(known or "")
        if current is not None and services.sent_fingerprint(self.device_key, service_id) == sent:
            profile = current  # nothing changed since Open27 last saved it
        else:
            profile = await self.save_profile(service["provider_id"], base_url=base_url, api_key=key, capabilities=caps,
                                              display_name=name, profile_id=known if current is not None else None)
            services.remember_profile(self.device_key, service_id, profile["id"], sent)
        if verify and profile.get("credential_status") != "valid":
            await self.test_profile(profile["id"])  # CODIE's own test marks the credential valid when it passes
        return profile["id"]

    @staticmethod
    def _device_url(service: dict[str, Any], url: str) -> str | None:
        if service["provider_id"] == LOCAL_SERVER and not service.get("is_app"):
            url = with_api_path(url)
        return url or None

    async def test_service(self, service_id: str, services: ServiceStore) -> TestResult:
        """Push the service to the device and run the device's own connection test."""
        return await self.test_profile(await self.sync_service(service_id, services, verify=False))

    async def apply_routes(
        self,
        routes: dict[str, dict[str, Any]],
        services: ServiceStore,
        *,
        backend: str | None = None,
    ) -> dict[str, Any]:
        """Route each job given in ``routes``; jobs left out stay as they are. Backs up first.

        ``routes`` maps a job (``llm``, ``vlm``, ``asr``, ``tts``, ``memory``) to ``{"target": "cloud"}``,
        ``{"target": "service", "service_id": ..., "model": ..., "voice": ..., "options": {...}}`` or, for
        ``memory`` only, ``{"target": "language"}`` (same as Language, CODIE's default).

        ``options`` are checked against the catalog's ``route_options`` for that service type. Left out, a route
        that stays on the same service keeps its options; a route moving elsewhere starts without any.
        Refused before any write unless CODIE is in the Speech Pipeline mode. With no routes, only the backend is
        settled (``local_harness`` while a job uses a service), for when CODIE switched it herself.
        """
        if not routes:  # no job changes: put CODIE back in step (credentials tested, backend) after she changed
            await self._require_editable()
            if self.applied():
                in_use = {r.get("profile_id") for r in await self._get("/capability-routes") or [] if r.get("target_type") == "provider"}
                for sid, pid in services.profiles_for(self.device_key).items():
                    if pid in in_use and services.exists(sid):
                        await self.sync_service(sid, services)
                await self._settle_backend(backend)
            return await self.status(services)
        catalog = {c.get("id"): c for c in await self.catalog()}
        plan: dict[str, dict[str, Any]] = {}
        thinking: dict[str, dict[str, bool]] = {}  # service id -> job -> thinking off, for jobs whose options were given
        for job, r in routes.items():
            if job not in JOBS:
                raise errors.InvalidRequest(f"jobs must be some of {', '.join(JOBS)}")
            r = r or {}
            target = r.get("target")
            if target == "cloud":
                plan[job] = {"target": "cloud"}
            elif target == "language" and job == MEMORY:
                plan[job] = {"target": "language"}
            elif target == "service":
                sid = str(r.get("service_id") or "")
                service = services.get(sid)
                if OPTION_CAPABILITY.get(job, job) not in await self._supported(service["provider_id"]):
                    raise errors.InvalidRequest(f"{service['name']} can't do the {job} job")
                if not r.get("model"):
                    raise errors.InvalidRequest(f"Choose a model for the {job} job")
                entry = catalog.get(service["provider_id"]) or {}
                options = None
                if isinstance(r.get("options"), dict) and job in THINKING_JOBS:
                    off = r["options"].get("reasoning_effort") == THINKING_OFF
                    if off and not service.get("relay"):
                        raise errors.InvalidRequest(f"Thinking can only be turned off for a service CODIE reaches through "
                                                    f"Open27's relay; {service['name']} isn't one")
                    thinking.setdefault(sid, {})[job] = off
                    if off:
                        r = {**r, "options": {k: v for k, v in r["options"].items() if k != "reasoning_effort"}}
                if r.get("options") is not None:
                    options = validate_options(r["options"], route_controls(entry, job, chosen_format(entry, job)), job)
                plan[job] = {"target": "service", "service_id": sid, "model": str(r["model"]), "voice": str(r.get("voice") or ""),
                             "options": options}
            else:
                raise errors.InvalidRequest("each job's 'target' must be 'cloud' or 'service'" +
                                            (", or 'language' for memory" if job == MEMORY else ""))
        if backend not in (None, "cloud", "local_harness"):
            raise errors.InvalidRequest("'backend' must be cloud or local_harness")

        architecture = await self._require_editable()
        await self._ensure_backup()
        current = {r.get("capability"): r for r in await self._get("/capability-routes") or []}
        synced: dict[str, str] = {}
        for job, p in plan.items():
            cap = native_capability(job, architecture)
            if p["target"] == "cloud":
                body = dict(CLOUD_ROUTE)
            elif p["target"] == "language":
                body = dict(LANGUAGE_ROUTE)
            else:
                sid = p["service_id"]
                if sid not in synced:
                    synced[sid] = await self.sync_service(sid, services)
                body = {"target_type": "provider", "profile_id": synced[sid],
                        "api_format": await self._api_format(synced[sid], job),
                        "model": p["model"], "voice": p["voice"] if job == "tts" else ""}
                body["options_json"] = (json.dumps(p["options"], separators=(",", ":")) if p["options"] is not None
                                        else self._keep_options(current.get(cap), body))
            await self._retry(lambda: self.client.put(f"{AI}/capability-routes/{cap}", json=body))
        for sid, jobs in thinking.items():
            if services.get(sid).get("relay"):
                services.update(sid, job_settings={job: {"thinking_off": off} for job, off in jobs.items()})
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
            if o and any((r.get(f) or "") != (o.get(f) or "") for f in ROUTE_FIELDS):
                body = {f: o.get(f) or "" for f in ROUTE_FIELDS}
                body["options_json"] = o.get("options_json") or "{}"  # always explicit, so added options are removed too
                await self._retry(lambda: self.client.put(f"{AI}/capability-routes/{r['capability']}", json=body))
        for pid in now["profile_ids"]:
            if pid not in before["profile_ids"]:
                await self.delete_profile(pid)
        self.backup_path.unlink()
        return True
