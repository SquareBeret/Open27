# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
#
# Copyright (c) 2026 Square Beret

"""Body controls: character, outfit, lights, screen, animation, morph and expression.

Several of these use the device's editor-style calls (animation preview, morph
preview, expression test). They need the current model identity
(``load_generation``, fingerprints, revisions), which Open27 reads fresh
before each call. If the model changed in between, the device answers
``MODEL_CHANGED``, which surfaces as :class:`~open27.transport.errors.ModelChanged`
and is never retried with stale data.

The capability report (:mod:`open27.capabilities`) says which of these are
verified on real hardware.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import uuid
from typing import Any, AsyncIterator, Awaitable, Callable

from .transport import errors
from .transport.client import DeviceClient

log = logging.getLogger(__name__)

_MODEL = "/data/user/character/model"
_ANIMATION = "/data/user/character/model/animation-bindings"
_EXPRESSION = "/data/user/character/model/expression-bindings"


class Body:
    def __init__(
        self,
        client: DeviceClient,
        *,
        poll_interval: float = 0.25,
        load_timeout: float = 30.0,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.client = client
        self.poll_interval = poll_interval
        self.load_timeout = load_timeout
        self._sleep = sleep

    async def _get(self, path: str) -> Any:
        return (await self.client.get(path)).data

    # ----- character and outfit -----------------------------------------
    async def characters(self) -> list[dict[str, Any]]:
        return await self._get("/data/user/character/list") or []

    async def current_slot(self) -> dict[str, Any]:
        """``{slot_number, selected_cloth, version}``."""
        return await self._get("/data/user/slot") or {}

    async def model(self) -> dict[str, Any]:
        """Current model: slot, cloth, ``load_generation``, loading state, morphs."""
        return await self._get(_MODEL) or {}

    async def switch_slot(self, slot_number: int, *, wait: bool = True, correlation_id: str | None = None) -> dict[str, Any]:
        """Switch character slot (1-5). With ``wait``, return the model once it has finished loading."""
        if not 1 <= int(slot_number) <= 5:
            raise errors.InvalidRequest("slot_number must be 1-5")
        await self.client.put("/data/user/slot", json={"slot_number": int(slot_number)}, correlation_id=correlation_id)
        if not wait:
            return {}
        return await self.wait_for_model(slot_number=int(slot_number), correlation_id=correlation_id)

    async def wait_for_model(self, *, slot_number: int | None = None, correlation_id: str | None = None) -> dict[str, Any]:
        """Poll until the model is loaded (and in ``slot_number`` if given). Raises on load error or timeout."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.load_timeout
        while True:
            model = await self.model()
            if model.get("load_error"):
                raise errors.Open27Error("The character model failed to load", code="LOAD_ERROR",
                                         correlation_id=correlation_id, details=model)
            ready = not model.get("loading") and (slot_number is None or model.get("slot_number") == slot_number)
            if ready:
                return model
            if loop.time() >= deadline:
                raise errors.RequestTimeout("The character model is still loading", correlation_id=correlation_id)
            await self._sleep(self.poll_interval)

    async def apply_outfit(self, selected_cloth: int, *, slot_number: int | None = None, correlation_id: str | None = None) -> dict[str, Any]:
        """Apply an outfit, keeping the character's outfit list and links unchanged."""
        slot = slot_number or (await self.current_slot()).get("slot_number")
        character = next((c for c in await self.characters() if c.get("slot_number") == slot), None)
        if character is None:
            raise errors.InvalidRequest(f"No character in slot {slot}")
        body = {
            "slot_number": slot,
            "selected_cloth": int(selected_cloth),
            "available_cloths": character.get("available_cloths", ""),
            "link_other_original_cloth": character.get("link_other_original_cloth", ""),
        }
        return (await self.client.post("/data/user/character/outfit/apply", json=body, correlation_id=correlation_id)).data or {}

    # ----- lights -------------------------------------------------------
    async def light_switch(self) -> dict[str, Any]:
        """``{enabled, musicEnabled, normalEnabled}``."""
        return await self._get("/data/user/light-master-switch") or {}

    async def set_light_switch(self, *, enabled: bool | None = None, music: bool | None = None,
                               normal: bool | None = None, correlation_id: str | None = None) -> dict[str, Any]:
        """Send only the switches given; the device leaves omitted ones unchanged.

        ``normalEnabled`` overrides ``enabled`` on the device, so re-sending the current
        ``normalEnabled`` alongside ``enabled: false`` would leave the lights on.
        """
        body = {k: v for k, v in (("enabled", enabled), ("musicEnabled", music), ("normalEnabled", normal)) if v is not None}
        if not body:
            raise errors.InvalidRequest("Give at least one of enabled, music, normal")
        return (await self.client.post("/data/user/light-master-switch", json=body, correlation_id=correlation_id)).data or {}

    async def light_projects(self) -> list[dict[str, Any]]:
        return await self._get("/data/user/light-projects") or []

    async def applied_light(self) -> dict[str, Any]:
        return await self._get("/data/user/light-projects/applied") or {}

    async def apply_light(self, project_id: str, *, correlation_id: str | None = None) -> dict[str, Any]:
        return (await self.client.post(f"/data/user/light-projects/{project_id}/apply", correlation_id=correlation_id)).data or {}

    async def preview_light(self, project_id: str, *, correlation_id: str | None = None) -> dict[str, Any]:
        return (await self.client.post("/data/user/light-projects/preview", json={"project_id": project_id},
                                       correlation_id=correlation_id)).data or {}

    async def stop_light_preview(self, *, correlation_id: str | None = None) -> dict[str, Any]:
        return (await self.client.post("/data/user/light-projects/preview/stop", correlation_id=correlation_id)).data or {}

    # ----- screen -------------------------------------------------------
    async def screen(self) -> dict[str, Any]:
        return await self._get("/data/user/device/screen") or {}

    async def set_screen(self, on: bool, *, correlation_id: str | None = None) -> dict[str, Any]:
        return (await self.client.put("/data/user/device/screen", json={"on": bool(on)}, correlation_id=correlation_id)).data or {}

    async def brightness(self) -> dict[str, Any]:
        """``{level: 0-100 or null, writable}``."""
        return await self._get("/data/user/device/brightness") or {}

    async def set_brightness(self, level: int, *, correlation_id: str | None = None) -> dict[str, Any]:
        if not 0 <= int(level) <= 100:
            raise errors.InvalidRequest("Brightness level must be 0-100")
        return (await self.client.put("/data/user/device/brightness", json={"level": int(level)},
                                      correlation_id=correlation_id)).data or {}

    async def device_state(self) -> dict[str, Any]:
        """Screen on, locked, conversation blocked, game mode."""
        return await self._get("/data/user/device/state") or {}

    # ----- animation ----------------------------------------------------
    async def animation_library(self) -> dict[str, Any]:
        """The full animation catalog (entries with contexts and usages) plus the model snapshot.

        About 800 entries on a real CODIE; the first read after a while can take well over 10 s.
        """
        return (await self.client.get(_ANIMATION, timeout=30.0)).data or {}

    async def find_animations(self, *, context: str | None = None, name: str | None = None,
                              kind: str | None = None) -> list[dict[str, Any]]:
        """Library entries matching a context tag (e.g. ``"talk"``, ``"calm"``), a name fragment, or a kind."""
        entries = (await self.animation_library()).get("entries") or []
        return [
            e for e in entries
            if (context is None or context in (e.get("contexts") or []))
            and (name is None or name.lower() in str(e.get("name", "")).lower())
            and (kind is None or e.get("kind") == kind)
        ]

    @staticmethod
    def _animation_identity(library: dict[str, Any]) -> dict[str, Any]:
        snapshot = library.get("snapshot") or {}
        profile = snapshot.get("profile") or library.get("profile") or {}
        return {
            "slot_id": snapshot.get("slot_id"),
            "cloth_id": snapshot.get("cloth_id"),
            "load_generation": snapshot.get("load_generation"),
            "fingerprint": snapshot.get("fingerprint"),
            "revision": profile.get("revision", "0"),
            "expected_user_generation": str(library.get("user_generation", "0")),
        }

    @staticmethod
    def _animation_entry(library: dict[str, Any], animation_id: str) -> dict[str, Any]:
        for entry in (library.get("entries") or []) + (library.get("available") or []):
            if str(entry.get("animation_id")) == str(animation_id):
                return entry
        raise errors.InvalidRequest(f"Animation {animation_id} is not in this model's library")

    @classmethod
    def _animation_item(cls, library: dict[str, Any], animation_id: str) -> dict[str, Any]:
        entry = cls._animation_entry(library, animation_id)
        return {k: entry[k] for k in ("animation_id", "kind", "name", "source_id") if k in entry}

    async def preview_animation(self, animation_id: str, *, correlation_id: str | None = None) -> dict[str, Any]:
        """Play one library entry now (editor preview; may behave differently during normal use).

        The device may hold the request open while the animation plays, so the
        timeout is sized to the animation's length.
        """
        library = await self.animation_library()
        entry = self._animation_entry(library, animation_id)
        body = {"action": "preview", **self._animation_identity(library), "item": self._animation_item(library, animation_id)}
        timeout = max(15.0, float(entry.get("duration_seconds") or 0) + 10.0)
        return (await self.client.post(_ANIMATION, json=body, correlation_id=correlation_id, timeout=timeout)).data or {}

    async def set_animation_preference(self, animation_id: str, *, selection_boost: str | None = None,
                                       user_tags: list[str] | None = None, correlation_id: str | None = None) -> dict[str, Any]:
        """Steer how often the device picks an animation on its own."""
        library = await self.animation_library()
        preference: dict[str, Any] = {}
        if selection_boost is not None:
            preference["selection_boost"] = selection_boost
        if user_tags is not None:
            preference["user_tags"] = list(user_tags)
        body = {"action": "preference", **self._animation_identity(library),
                "item": self._animation_item(library, animation_id), "preference": preference}
        return (await self.client.post(_ANIMATION, json=body, correlation_id=correlation_id)).data or {}

    # ----- morph --------------------------------------------------------
    async def _morph_request(self, body: dict[str, Any], model: dict[str, Any] | None, correlation_id: str | None) -> dict[str, Any]:
        model = model or await self.model()
        body = {**body, "load_generation": model.get("load_generation"),
                "slot_number": model.get("slot_number"), "cloth_number": model.get("cloth_number")}
        return (await self.client.post(f"{_MODEL}/control", json=body, correlation_id=correlation_id)).data or {}

    async def preview_morph(self, ref: dict[str, Any], value: float, *, model: dict[str, Any] | None = None,
                            correlation_id: str | None = None) -> dict[str, Any]:
        """Set a blend shape (0-1) without saving it. ``ref`` comes from :meth:`model` ``morphs``."""
        if not 0.0 <= float(value) <= 1.0:
            raise errors.InvalidRequest("Morph value must be 0-1")
        return await self._morph_request({"action": "preview", "target": "morph", "ref": ref, "value": float(value)},
                                         model, correlation_id)

    async def reset_morph(self, ref: dict[str, Any], *, model: dict[str, Any] | None = None,
                          correlation_id: str | None = None) -> dict[str, Any]:
        return await self._morph_request({"action": "reset", "target": "morph", "ref": ref}, model, correlation_id)

    async def reset_morphs(self, *, model: dict[str, Any] | None = None, correlation_id: str | None = None) -> dict[str, Any]:
        return await self._morph_request({"action": "reset_all", "target": "morph"}, model, correlation_id)

    # ----- expression ---------------------------------------------------
    async def expression_bindings(self) -> dict[str, Any]:
        """Expression channels (including visemes such as ``aa``/``ih``/``ou``) and their morph bindings."""
        return await self._get(_EXPRESSION) or {}

    @contextlib.asynccontextmanager
    async def expression_test(self, key: str, *, heartbeat_every: float = 5.0, allow_unsupported: bool = False,
                              correlation_id: str | None = None) -> AsyncIterator[dict[str, Any]]:
        """Hold an expression channel on (editor test mode) for the duration of the ``async with`` block.

        The editor owner is always released on exit, including on errors and cancellation.
        """
        data = await self.expression_bindings()
        snapshot = data.get("snapshot") or {}
        channel = next((c for c in snapshot.get("channels") or [] if c.get("key") == key), None)
        if channel is None:
            raise errors.InvalidRequest(f"Unknown expression channel {key!r}")
        if not channel.get("supported") and not allow_unsupported:
            raise errors.Unsupported(f"Expression channel {key!r} has no bound morph targets on this model")
        owner = "open27-" + uuid.uuid4().hex
        identity = {
            "owner": owner,
            "slot_id": snapshot.get("slot_id"),
            "cloth_id": snapshot.get("cloth_id"),
            "load_generation": snapshot.get("load_generation"),
            "fingerprint": snapshot.get("fingerprint"),
            "revision": snapshot.get("revision", "0"),
            "expected_user_generation": str(data.get("user_generation", "0")),
        }
        await self.client.post(_EXPRESSION, json={"action": "test", **identity, "profile": snapshot.get("profile") or {},
                                                  "test_key": key}, correlation_id=correlation_id)

        async def heartbeat() -> None:
            while True:
                await self._sleep(heartbeat_every)
                await self.client.post(_EXPRESSION, json={"action": "heartbeat", **identity})

        beat = asyncio.create_task(heartbeat())
        try:
            yield snapshot
        finally:
            beat.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await beat
            try:
                await asyncio.shield(self.client.post(_EXPRESSION, json={"action": "cancel", **identity}))
            except errors.Open27Error as exc:
                log.warning("Could not release expression test owner: %s", exc.kind)

    async def test_expression(self, key: str, seconds: float = 1.5, **kwargs: Any) -> None:
        """Show an expression channel for ``seconds``, then release it."""
        async with self.expression_test(key, **kwargs):
            await self._sleep(seconds)
