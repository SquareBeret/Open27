# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
#
# Copyright (c) 2026 Square Beret

"""Watch what CODIE depends on outside itself, and say plainly when it stops answering.

For each job routed to a saved service the watcher checks, from this
computer, that the service answers (for a relayed service: that Open27's relay
is running and the server behind it answers), and reads CODIE's own provider
error record for that job's profile. A job's health is:

* ``ok``: the service answers and CODIE hasn't reported a newer error;
* ``unreachable``: the service didn't answer twice in a row (one miss is
  treated as a blip);
* ``error``: CODIE reported a failure for this job's profile since the last
  check, even though the service answers from here;
* ``checking``: the first check missed; one more decides.

Jobs on CODE27's cloud aren't watched. Changes are published as
``route.health`` events.

Nothing moves to CODE27's cloud unless the user has turned on automatic
fallback (off by default); otherwise the page offers a one-click switch.
"""

from __future__ import annotations

import logging
import time
from typing import TYPE_CHECKING, Any, Callable

from ..provider.relay import answers_http, split_target
from ..transport import errors

if TYPE_CHECKING:  # pragma: no cover
    from .server import Service

log = logging.getLogger("open27.watch")
FAILURES_TO_ALERT = 2
JOB_NAMES = {"llm": "Language", "asr": "Speech recognition", "tts": "CODIE's voice", "vlm": "Vision", "memory": "Memory"}


class RouteWatcher:
    def __init__(self, svc: "Service", *, clock: Callable[[], float] = time.time, timeout: float = 4.0) -> None:
        self.svc = svc
        self.clock = clock
        self.timeout = timeout
        self.health: dict[str, dict[str, dict[str, Any]]] = {}   # device -> job -> health
        self._misses: dict[tuple[str, str], int] = {}
        self._checked_at: dict[tuple[str, str], int] = {}        # ms of the last check of each job
        self.fallbacks: dict[str, list[dict[str, Any]]] = {}     # device -> jobs moved to the cloud automatically
        self._seen_error: dict[str, tuple[Any, ...] | None] = {}  # device -> CODIE's error record at the last check
        self._logged_error: dict[str, tuple[Any, ...]] = {}       # device -> the error record last put in the log
        self._ignored: dict[str, bool] = {}                        # device -> services ignored (cloud backend) at the last check

    def snapshot(self, device_id: str) -> dict[str, dict[str, Any]]:
        return {job: dict(h) for job, h in self.health.get(device_id, {}).items()}

    async def _service_answers(self, route: dict[str, Any], defaults: dict[str, str]) -> tuple[bool, str]:
        sid = route.get("service_id")
        if route.get("relay") and sid:
            relay = self.svc.relays.get(sid)
            if relay is None:
                return False, "Open27's relay for it isn't running"
            service = self.svc.services.get(sid)
            host, port, path = split_target(service["base_url"])
            if not await answers_http(f"http://{host}:{port}{path}/models", self.timeout):
                return False, f"{service['name']} isn't answering on this computer"
            return True, ""
        url = route.get("base_url") or defaults.get(route.get("provider") or "", "")
        if not url:
            return True, ""  # nothing to check from here; rely on CODIE's error record
        if not await answers_http(url.rstrip("/") + "/models", self.timeout):
            return False, f"{route.get('service_name') or 'The service'} isn't answering"
        return True, ""

    async def check(self, device_id: str) -> dict[str, dict[str, Any]]:
        """Check every job of one device that's routed to a service. Returns the job health map."""
        device = self.svc.device(device_id)
        status = await device.provider.status(self.svc.services)
        defaults = {c.get("id"): c.get("default_base_url") or "" for c in await device.provider.catalog()}
        latest = await device.provider.latest_error()
        # CODIE keeps its last error after later successes, and its clock may differ from ours, so an error
        # counts only when the record changed since the previous check (the first check just notes it).
        record = (latest.get("profile_id"), latest.get("occurred_at_ms"), latest.get("code"), latest.get("message")) if latest else None
        fresh_error = device_id in self._seen_error and record is not None and record != self._seen_error[device_id]
        self._seen_error[device_id] = record
        now = int(self.clock() * 1000)
        current = self.health.setdefault(device_id, {})
        watched = set()
        for route in status.get("routes", []):
            job = route["capability"]
            if route.get("target") != "provider":
                continue
            watched.add(job)
            key = (device_id, job)
            answers, problem = await self._service_answers(route, defaults)
            device_error = ""
            if fresh_error and latest.get("profile_id") == route.get("profile_id"):
                device_error = latest.get("message") or latest.get("code") or "CODIE reported an error"
            self._checked_at[key] = now
            self._misses[key] = 0 if answers else self._misses.get(key, 0) + 1
            previous = current.get(job, {})
            if not answers and self._misses[key] >= FAILURES_TO_ALERT:
                state, detail = "unreachable", problem
            elif not answers:
                state, detail = previous.get("state", "checking"), previous.get("detail", "")  # one miss: wait and see
            elif device_error:
                state, detail = "error", f"CODIE reported: {device_error}"
            else:
                state, detail = "ok", ""
            entry = {"state": state, "detail": detail, "service_id": route.get("service_id"),
                     "service_name": route.get("service_name"), "checked_at_ms": now,
                     "since_ms": previous.get("since_ms", now) if previous.get("state") == state else now}
            current[job] = entry
            if previous.get("state") != state:
                self._publish(device_id, job, entry)
            if state == "unreachable" and self.svc.settings.auto_fallback:
                await self._fall_back(device_id, job, entry)
        self._note_backend(device_id, status)
        for job in list(current):
            if job not in watched:  # moved back to the cloud: nothing to watch
                current.pop(job)
                self._misses.pop((device_id, job), None)
                self._checked_at.pop((device_id, job), None)
        return self.snapshot(device_id)

    def _note_backend(self, device_id: str, status: dict[str, Any]) -> None:
        """Log when CODIE's backend stops (or starts again) using the services jobs are routed to."""
        ignored = bool(status.get("services_ignored"))
        if self._ignored.get(device_id, False) == ignored:
            self._ignored[device_id] = ignored
            return
        self._ignored[device_id] = ignored
        jobs = [r["capability"] for r in status.get("routes", []) if r.get("target") == "provider"]
        self.svc.publish({"source": "open27", "topic": "provider.backend", "device_id": device_id,
                          "data": {"backend": status.get("backend"), "services_ignored": ignored, "jobs": jobs,
                                   "reason": status.get("services_ignored_reason") if ignored else None},
                          "at_ms": int(self.clock() * 1000)})

    def _publish(self, device_id: str, job: str, entry: dict[str, Any], **extra: Any) -> None:
        self.svc.publish({"source": "open27", "topic": "route.health", "device_id": device_id,
                          "data": {"job": job, **entry, **extra}, "at_ms": int(self.clock() * 1000)})

    async def _fall_back(self, device_id: str, job: str, entry: dict[str, Any]) -> None:
        """Only when the user turned automatic fallback on.

        Memory falls back to "same as Language" rather than CODE27's cloud: its contents (summaries, memories,
        diary) then go wherever the owner already chose for conversation.
        """
        device = self.svc.device(device_id)
        to = "language" if job == "memory" else "cloud"
        status = await device.provider.apply_routes({job: {"target": to}}, self.svc.services)
        await self.svc.prune_relays(device_id, status)
        record = {"job": job, "to": to, "service_name": entry.get("service_name"), "at_ms": int(self.clock() * 1000)}
        self.fallbacks.setdefault(device_id, []).append(record)
        self.health.get(device_id, {}).pop(job, None)
        self._publish(device_id, job, {**entry, "state": "fell_back"}, fell_back=True)
        self.svc.publish({"source": "open27", "topic": "provider.applied", "device_id": device_id, "data": status,
                          "at_ms": record["at_ms"]})
        log.warning("%s on %s moved to CODE27's cloud because %s stopped answering", JOB_NAMES.get(job, job),
                    device_id, entry.get("service_name"))

    async def check_errors(self, device_id: str) -> dict[str, Any] | None:
        """Read CODIE's latest AI service error record and publish it once if it's new (for the activity log).

        Runs on the log cycle, separately from the health checks. A record already in the log (for example
        from before a restart) isn't repeated. Returns the published event's data, or None.
        """
        device = self.svc.device(device_id)
        try:
            latest = await device.provider._get("/provider-errors/latest") or {}
        except errors.Unsupported:  # answered, but no error record on this firmware
            latest = {}
        except Exception:
            self.svc.note_online(device_id, False)
            return None
        self.svc.note_online(device_id, True)
        if not latest:
            return None
        key = (latest.get("profile_id"), latest.get("occurred_at_ms"), latest.get("code"), latest.get("message"))
        if self._logged_error.get(device_id) == key:
            return None
        self._logged_error[device_id] = key
        if any(e.get("topic") == "provider.error" and e.get("device_id") == device_id
               and (e["details"].get("profile_id"), e["details"].get("occurred_at_ms"), e["details"].get("code"),
                    e["details"].get("message")) == key for e in self.svc.activity.entries):
            return None
        sid = next((s for s, p in self.svc.services.profiles_for(device.provider.device_key).items()
                    if p == latest.get("profile_id")), None)
        service = next((s for s in self.svc.services.list() if s["id"] == sid), None) if sid else None
        data = {k: latest.get(k) for k in ("profile_id", "provider_id", "code", "message", "occurred_at_ms", "retryable")}
        data.update({"service_id": sid, "service_name": service["name"] if service else None})
        self.svc.publish({"source": "open27", "topic": "provider.error", "device_id": device_id, "data": data,
                          "at_ms": int(self.clock() * 1000)})
        return data

    async def check_errors_all(self) -> None:
        for creds in self.svc.store.list():
            await self.check_errors(creds.device_id)

    async def check_all(self) -> None:
        for creds in self.svc.store.list():
            try:
                await self.check(creds.device_id)
            except Exception as exc:  # device offline: skip this round
                log.info("health check for %s skipped: %s", creds.device_id, exc)
