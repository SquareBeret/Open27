# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
#
# Copyright (c) 2026 Square Beret

"""Services the user has set up (a model server, a cloud service, their own app).

Services are kept by Open27 on this computer, in ``services.json`` in the
config folder (next to ``credentials.json``, with the same protection: mode
0600 on POSIX, the user profile's permissions on Windows). Only the services a
job actually uses are pushed to CODIE, as provider profiles, when routing is
applied.

API keys:

* are stored only in this file and sent only to the device;
* are never returned by :meth:`ServiceStore.list` / :meth:`ServiceStore.get`,
  never in ``repr`` and never logged;
* are read and written only through :meth:`ServiceStore.key` and the
  ``api_key`` argument of :meth:`create` / :meth:`update`, so a later move to
  the OS keychain changes this module alone.

The file also remembers which device profile belongs to which service, per
device, so Open27 can update its own profiles and remove the ones no job uses
without touching profiles the user created on the device.
"""

from __future__ import annotations

import ipaddress
import json
import os
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from ..credentials import default_config_dir
from ..transport import errors

_PUBLIC = ("id", "name", "provider_id", "base_url", "is_app", "relay", "relay_port", "relay_address",
           "thinking_off", "created_at_ms", "updated_at_ms")


_THINKING_NEEDS_RELAY = ("Thinking can only be turned off for a service on this computer that CODIE reaches "
                         "through Open27's relay")


def is_local_address(base_url: str) -> bool:
    """True when ``base_url`` points at this network (private, loopback or link-local address, or a .local/.lan name)."""
    host = (urlsplit(base_url if "//" in base_url else "//" + base_url).hostname or "").lower()
    if not host:
        return False
    if host.endswith((".local", ".lan", ".home.arpa")) or "." not in host:
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return ip.is_private or ip.is_loopback or ip.is_link_local


class ServiceStore:
    """Saved services, their keys, and the device profile each one uses on each device."""

    def __init__(self, path: str | os.PathLike[str] | None = None) -> None:
        self.path = Path(path) if path else default_config_dir() / "services.json"

    def __repr__(self) -> str:
        return f"ServiceStore(path={str(self.path)!r})"

    # ----- file --------------------------------------------------------------
    def _load(self) -> dict[str, Any]:
        if not self.path.exists():
            return {"version": 1, "services": {}, "device_profiles": {}}
        data = json.loads(self.path.read_text(encoding="utf-8"))
        data.setdefault("services", {})
        data.setdefault("device_profiles", {})
        data.setdefault("profile_sent", {})  # device -> service -> fingerprint of what was last saved on CODIE
        return data

    def _write(self, data: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".services-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(data, handle, indent=2)
            if os.name == "posix":
                os.chmod(tmp, 0o600)
            os.replace(tmp, self.path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)

    @staticmethod
    def _public(entry: dict[str, Any]) -> dict[str, Any]:
        out = {k: entry.get(k) for k in _PUBLIC}
        out["has_key"] = bool(entry.get("api_key"))
        out["thinking_off"] = bool(entry.get("thinking_off"))
        return out

    # ----- services -----------------------------------------------------------
    def list(self) -> list[dict[str, Any]]:
        items = [self._public(e) for e in self._load()["services"].values()]
        return sorted(items, key=lambda s: (s.get("created_at_ms") or 0, s["id"]))

    def exists(self, service_id: str) -> bool:
        return service_id in self._load()["services"]

    def get(self, service_id: str) -> dict[str, Any]:
        entry = self._load()["services"].get(service_id)
        if not entry:
            raise errors.InvalidRequest(f"No saved service with id {service_id!r}")
        return self._public(entry)

    def create(self, provider_id: str, name: str, *, base_url: str = "", api_key: str | None = None,
               is_app: bool = False, relay: bool = False, thinking_off: bool = False) -> dict[str, Any]:
        """``relay=True``: CODIE reaches ``base_url`` (a server on this computer) through Open27's relay.

        ``thinking_off=True`` (relayed services only): the relay asks the model not to think
        (``reasoning_effort: "none"``) on every chat request CODIE sends it, whatever depth CODIE asked for.
        """
        if not provider_id:
            raise errors.InvalidRequest("'provider_id' is required")
        if not (name or "").strip():
            raise errors.InvalidRequest("'name' is required")
        now = int(time.time() * 1000)
        entry = {"id": uuid.uuid4().hex[:12], "name": name.strip(), "provider_id": provider_id,
                 "base_url": (base_url or "").strip().rstrip("/"), "is_app": bool(is_app), "relay": bool(relay),
                 "thinking_off": bool(thinking_off), "created_at_ms": now, "updated_at_ms": now}
        if relay and not entry["base_url"]:
            raise errors.InvalidRequest("A relayed service needs the server's address on this computer")
        if thinking_off and not relay:
            raise errors.InvalidRequest(_THINKING_NEEDS_RELAY)
        if api_key:
            entry["api_key"] = api_key
        data = self._load()
        data["services"][entry["id"]] = entry
        self._write(data)
        return self._public(entry)

    def update(self, service_id: str, *, name: str | None = None, base_url: str | None = None,
               api_key: str | None = None, is_app: bool | None = None, relay: bool | None = None,
               thinking_off: bool | None = None) -> dict[str, Any]:
        """Change fields that are given. ``api_key=None`` keeps the key, ``""`` removes it."""
        data = self._load()
        entry = data["services"].get(service_id)
        if not entry:
            raise errors.InvalidRequest(f"No saved service with id {service_id!r}")
        if name is not None:
            if not name.strip():
                raise errors.InvalidRequest("'name' can't be empty")
            entry["name"] = name.strip()
        if base_url is not None:
            entry["base_url"] = base_url.strip().rstrip("/")
        if is_app is not None:
            entry["is_app"] = bool(is_app)
        if relay is not None:
            entry["relay"] = bool(relay)
            if not relay:
                entry.pop("relay_address", None)
                entry["thinking_off"] = False
        if thinking_off is not None:
            if thinking_off and not entry.get("relay"):
                raise errors.InvalidRequest(_THINKING_NEEDS_RELAY)
            entry["thinking_off"] = bool(thinking_off)
        if api_key is not None:
            if api_key:
                entry["api_key"] = api_key
            else:
                entry.pop("api_key", None)
        entry["updated_at_ms"] = int(time.time() * 1000)
        self._write(data)
        return self._public(entry)

    def delete(self, service_id: str) -> bool:
        """Forget a service. Its device profiles are removed from CODIE at the next apply or restore."""
        data = self._load()
        existed = data["services"].pop(service_id, None) is not None
        if existed:
            self._write(data)
        return existed

    def set_relay(self, service_id: str, address: str | None, port: int | None = None) -> None:
        """Record where the relay for this service listens (``"192.168.1.20:11435"``), or that it isn't running."""
        data = self._load()
        entry = data["services"].get(service_id)
        if not entry:
            return
        if address:
            entry["relay_address"] = address
        else:
            entry.pop("relay_address", None)
        if port:
            entry["relay_port"] = int(port)
        self._write(data)

    def device_base_url(self, service_id: str) -> str:
        """The address CODIE should use: the relay's for a relayed service, otherwise the saved one."""
        entry = self.get(service_id)
        if entry.get("relay"):
            if not entry.get("relay_address"):
                raise errors.InvalidRequest(f"The relay for {entry['name']} isn't running")
            from .relay import relayed_url
            host, port = entry["relay_address"].rsplit(":", 1)
            return relayed_url(entry["base_url"], host, int(port))
        return entry.get("base_url") or ""

    def key(self, service_id: str) -> str | None:
        """The service's API key, for sending to the device. Nothing else should read it."""
        entry = self._load()["services"].get(service_id)
        return (entry or {}).get("api_key") or None

    # ----- device profiles ----------------------------------------------------
    def profiles_for(self, device_id: str) -> dict[str, str]:
        """``{service_id: device profile id}`` for Open27's own profiles on one device."""
        return dict(self._load()["device_profiles"].get(device_id, {}))

    def remember_profile(self, device_id: str, service_id: str, profile_id: str, sent: str | None = None) -> None:
        data = self._load()
        data["device_profiles"].setdefault(device_id, {})[service_id] = profile_id
        if sent is not None:
            data["profile_sent"].setdefault(device_id, {})[service_id] = sent
        self._write(data)

    def sent_fingerprint(self, device_id: str, service_id: str) -> str | None:
        """Fingerprint of the profile Open27 last saved on CODIE for this service (address, name, jobs, key)."""
        return self._load()["profile_sent"].get(device_id, {}).get(service_id)

    def forget_profile(self, device_id: str, profile_id: str) -> None:
        data = self._load()
        mapping = data["device_profiles"].get(device_id, {})
        for sid in [s for s, p in mapping.items() if p == profile_id]:
            mapping.pop(sid)
            data["profile_sent"].get(device_id, {}).pop(sid, None)
        self._write(data)

    # ----- saved configurations -------------------------------------------------
    def configurations(self) -> list[dict[str, Any]]:
        """Saved routing setups, each with ``problems``: jobs whose saved service no longer exists."""
        data = self._load()
        out = []
        for c in data.get("configurations", {}).values():
            problems = {job: "The saved service was deleted; choose a new one"
                        for job, r in c["routes"].items()
                        if r.get("target") == "service" and r.get("service_id") not in data["services"]}
            out.append({**c, "problems": problems})
        return sorted(out, key=lambda c: (c.get("created_at_ms") or 0, c["id"]))

    def save_configuration(self, name: str, routes: dict[str, Any], orchestrator: str) -> dict[str, Any]:
        """Store a routing setup under a name. Holds service ids and models, never keys."""
        if not (name or "").strip():
            raise errors.InvalidRequest("'name' is required")
        if orchestrator not in ("codie", "app"):
            raise errors.InvalidRequest("'orchestrator' must be 'codie' or 'app'")
        if not isinstance(routes, dict) or not routes:
            raise errors.InvalidRequest("'routes' must name at least one job")
        clean: dict[str, Any] = {}
        for job, r in routes.items():
            if job not in ("llm", "vlm", "asr", "tts", "memory") or not isinstance(r, dict):
                raise errors.InvalidRequest("jobs must be some of llm, vlm, asr, tts, memory")
            if r.get("target") == "cloud":
                clean[job] = {"target": "cloud"}
            elif r.get("target") == "language" and job == "memory":
                clean[job] = {"target": "language"}
            elif r.get("target") == "service" and r.get("service_id"):
                clean[job] = {"target": "service", "service_id": str(r["service_id"]),
                              "model": str(r.get("model") or ""), "voice": str(r.get("voice") or "")}
                if isinstance(r.get("options"), dict) and r["options"]:
                    clean[job]["options"] = {str(k): v for k, v in r["options"].items()
                                             if isinstance(v, (str, int, float, bool))}
            else:
                raise errors.InvalidRequest("each job's 'target' must be 'cloud' or 'service' with a 'service_id'"
                                            " ('language' is also allowed for memory)")
        now = int(time.time() * 1000)
        entry = {"id": uuid.uuid4().hex[:12], "name": name.strip(), "routes": clean, "orchestrator": orchestrator,
                 "created_at_ms": now}
        data = self._load()
        data.setdefault("configurations", {})[entry["id"]] = entry
        self._write(data)
        return {**entry, "problems": {}}

    def delete_configuration(self, config_id: str) -> bool:
        data = self._load()
        existed = data.get("configurations", {}).pop(config_id, None) is not None
        if existed:
            self._write(data)
        return existed
