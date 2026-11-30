# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
#
# Copyright (c) 2026 Square Beret

"""Your own AI model against the simulated device (CR6 validations v1-v5)."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from open27.provider import ProviderSetup
from open27.sim import FakeDevice
from open27.transport import errors, pairing
from open27.transport.client import DeviceClient

KEY = "sk-test-secret-123"
LAN_URL = "http://192.168.1.20:11434/v1"


class ProviderCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.device = FakeDevice()
        self.client = DeviceClient("codie.test", 8081, transport=self.device.transport())
        challenge = await pairing.request_pairing(self.client)
        await pairing.confirm_pairing(self.client, challenge, self.device.displayed_code)
        self.tmp = tempfile.TemporaryDirectory()
        self.setup = ProviderSetup(self.client, backup_dir=self.tmp.name, busy_retries=2, busy_delay=0)

    async def asyncTearDown(self):
        await self.client.aclose()
        self.tmp.cleanup()

    def device_state(self):
        return (self.device.ai_backend, self.device.ai_architecture,
                {k: {f: v[f] for f in ("target_type", "profile_id", "api_format", "model", "voice")} for k, v in self.device.ai_routes.items()},
                sorted(self.device.ai_profiles))

    async def connect_local(self):
        profile = await self.setup.save_profile("custom_openai_compatible", base_url=LAN_URL, api_key=KEY)
        return profile, await self.setup.test_profile(profile["id"])


class ApplyRestoreTests(ProviderCase):
    async def test_default_apply_moves_only_the_language_model(self):
        before = self.device_state()
        profile, test = await self.connect_local()
        self.assertTrue(test.ok)
        self.assertEqual(test.models, ["sim-model", "sim-small"])
        status = await self.setup.apply(profile["id"], test.models[0])
        routes = {r["capability"]: r for r in status["routes"]}
        self.assertEqual(routes["llm"]["target"], "provider")
        self.assertEqual(routes["llm"]["model"], "sim-model")
        self.assertEqual(self.device.ai_routes["llm"]["api_format"], "openai_chat_completions")
        for cap in ("asr", "tts", "vlm"):
            self.assertEqual(routes[cap]["target"], "company_cloud")
        self.assertEqual(sorted(status["uses_code27_cloud"]), ["asr", "tts", "vlm"])
        # On hardware, spoken conversation ignores provider routes under the cloud backend
        self.assertEqual(self.device.ai_backend, "local_harness")
        self.assertTrue(status["applied"])

        self.assertTrue(await self.setup.restore())
        self.assertEqual(self.device_state(), before)
        self.assertFalse(self.setup.applied())
        self.assertFalse(await self.setup.restore(), "nothing left to restore")

    async def test_opt_in_capabilities_and_backend_also_restore(self):
        before = self.device_state()
        profile, test = await self.connect_local()
        await self.setup.apply(profile["id"], "sim-model", capabilities=["llm", "vlm"], backend="local_harness")
        self.assertEqual(self.device.ai_backend, "local_harness")
        self.assertEqual(self.device.ai_routes["vlm"]["target_type"], "provider")
        await self.setup.restore()
        self.assertEqual(self.device_state(), before)

    async def test_restore_works_from_a_new_process_after_a_crash(self):
        before = self.device_state()
        profile, _ = await self.connect_local()
        await self.setup.apply(profile["id"], "sim-model")
        del self.setup  # the process "crashes"; only the backup file survives
        fresh = ProviderSetup(self.client, backup_dir=self.tmp.name)
        self.assertTrue(fresh.applied())
        self.assertTrue(await fresh.restore())
        self.assertEqual(self.device_state(), before)

    async def test_second_apply_keeps_the_original_backup(self):
        before = self.device_state()
        profile, _ = await self.connect_local()
        await self.setup.apply(profile["id"], "sim-model")
        await self.setup.apply(profile["id"], "sim-small")
        await self.setup.restore()
        self.assertEqual(self.device_state(), before)

    async def test_unknown_capability_is_refused_before_any_change(self):
        profile, _ = await self.connect_local()
        with self.assertRaises(errors.InvalidRequest):
            await self.setup.apply(profile["id"], "sim-model", capabilities=["telepathy"])


class KeyTests(ProviderCase):
    async def test_key_goes_to_the_device_once_and_nowhere_else(self):
        profile, _ = await self.connect_local()
        await self.setup.apply(profile["id"], "sim-model")
        self.assertEqual(self.device.ai_profile_keys[profile["id"]], KEY)
        self.assertNotIn(KEY, repr(profile))
        self.assertNotIn(KEY, repr(await self.setup.status()))
        self.assertNotIn(KEY, repr(await self.setup.profiles()))
        for f in Path(self.tmp.name).iterdir():
            self.assertNotIn(KEY, f.read_text(encoding="utf-8"))

    async def test_updating_a_profile_without_a_key_keeps_the_old_one(self):
        profile, _ = await self.connect_local()
        await self.setup.save_profile("custom_openai_compatible", base_url="http://192.168.1.30:1234/v1", profile_id=profile["id"])
        self.assertEqual(self.device.ai_profile_keys[profile["id"]], KEY)
        self.assertEqual(self.device.ai_profiles[profile["id"]]["base_url"], "http://192.168.1.30:1234/v1")


class ReachabilityTests(ProviderCase):
    async def test_localhost_gets_a_plain_language_hint(self):
        profile = await self.setup.save_profile("custom_openai_compatible", base_url="http://localhost:11434/v1")
        result = await self.setup.test_profile(profile["id"])
        self.assertFalse(result.ok)
        self.assertIn("localhost", result.hint)
        self.assertIn("network address", result.hint)

    async def test_unreachable_server_hint_points_at_the_relay(self):
        profile = await self.setup.save_profile("custom_openai_compatible", base_url="http://unreachable.lan:11434/v1")
        result = await self.setup.test_profile(profile["id"])
        self.assertFalse(result.ok)
        self.assertIn("i/o timeout", result.error)
        self.assertIn("Reach it through Open27", result.hint)


class BackendTests(ProviderCase):
    async def test_privacy_counts_provider_jobs_as_code27_under_the_cloud_backend(self):
        from open27.provider.harness import privacy
        routes = [{"capability": "llm", "target": "provider", "base_url": "http://192.168.1.20:11434/v1"},
                  {"capability": "asr", "target": "company_cloud"}]
        self.assertEqual(privacy(routes, [], "local_harness")["jobs"]["llm"], "local")
        self.assertEqual(privacy(routes, [], "cloud")["jobs"]["llm"], "code27")

    async def test_backend_follows_the_routes(self):
        from open27.provider import ServiceStore
        services = ServiceStore(Path(self.tmp.name) / "services.json")
        local = services.create("custom_openai_compatible", "Ollama", base_url=LAN_URL)
        status = await self.setup.apply_routes({"llm": {"target": "service", "service_id": local["id"], "model": "sim-model"}}, services)
        self.assertEqual(self.device.ai_backend, "local_harness")
        self.assertEqual(status["privacy"]["jobs"]["llm"], "local")
        await self.setup.apply_routes({"llm": {"target": "cloud"}}, services)
        self.assertEqual(self.device.ai_backend, "cloud")  # the original, once nothing uses a provider


class BusyTests(ProviderCase):
    async def test_busy_device_is_retried_then_succeeds(self):
        profile, _ = await self.connect_local()
        self.device.inject("busy", count=2, path="/data/user/ai/capability-routes/llm")
        await self.setup.apply(profile["id"], "sim-model")
        self.assertEqual(self.device.ai_routes["llm"]["model"], "sim-model")

    async def test_active_conversation_is_reported_clearly(self):
        profile, _ = await self.connect_local()
        self.device.conversation_active = True
        with self.assertRaises(errors.DeviceBusy) as ctx:
            await self.setup.apply(profile["id"], "sim-model")
        self.assertIn("busy", ctx.exception.message)
        self.assertEqual(self.device.ai_routes["llm"]["target_type"], "company_cloud")
        self.device.conversation_active = False
        await self.setup.restore()
        self.assertEqual(self.device.ai_profiles, {})



class PerJobRoutingTests(ProviderCase):
    """CR7 v1, v3, v4: each job to its own saved service and model."""

    def make_services(self):
        from open27.provider import ServiceStore
        self.services = ServiceStore(Path(self.tmp.name) / "services.json")
        self.local = self.services.create("custom_openai_compatible", "Ollama", base_url=LAN_URL)
        self.cloud = self.services.create("openai", "GPT", api_key=KEY)
        return self.services

    async def test_two_services_with_different_models_then_exact_restore(self):
        services = self.make_services()
        before = self.device_state()
        status = await self.setup.apply_routes({
            "llm": {"target": "service", "service_id": self.local["id"], "model": "sim-model"},
            "vlm": {"target": "service", "service_id": self.cloud["id"], "model": "gpt-vision"},
        }, services)
        routes = {r["capability"]: r for r in status["routes"]}
        self.assertEqual(routes["llm"]["service_name"], "Ollama")
        self.assertEqual(routes["llm"]["model"], "sim-model")
        self.assertEqual(routes["vlm"]["service_name"], "GPT")
        self.assertEqual(routes["vlm"]["model"], "gpt-vision")
        self.assertNotEqual(routes["llm"]["profile_id"], routes["vlm"]["profile_id"])
        self.assertEqual(len(self.device.ai_profiles), 2)
        self.assertEqual(self.device.ai_profile_keys[routes["vlm"]["profile_id"]], KEY, "key sent to the device")
        self.assertEqual(status["privacy"], {"level": "partial", "jobs": {"asr": "code27", "llm": "local", "tts": "code27", "vlm": "outside"}})
        self.assertEqual(self.device.ai_routes["llm"]["api_format"], "openai_chat_completions")

        self.assertTrue(await self.setup.restore())
        self.assertEqual(self.device_state(), before)

    async def test_shared_service_gets_one_profile(self):
        services = self.make_services()
        await self.setup.apply_routes({
            "llm": {"target": "service", "service_id": self.cloud["id"], "model": "gpt-a"},
            "asr": {"target": "service", "service_id": self.cloud["id"], "model": "whisper-1"},
            "tts": {"target": "service", "service_id": self.cloud["id"], "model": "tts-1", "voice": "alloy"},
        }, services)
        self.assertEqual(len(self.device.ai_profiles), 1)
        self.assertEqual(self.device.ai_routes["tts"]["voice"], "alloy")
        self.assertEqual(self.device.ai_routes["asr"]["voice"], "", "voice only applies to tts")

    async def test_switching_a_job_removes_the_unused_profile_but_not_the_users_own(self):
        services = self.make_services()
        mine = await self.client.post("/data/user/ai/provider-profiles", json={"provider_id": "xai", "display_name": "My Grok"})
        user_pid = mine.data["id"]
        await self.setup.apply_routes({"vlm": {"target": "service", "service_id": self.cloud["id"], "model": "gpt-vision"}}, services)
        gpt_pid = self.device.ai_routes["vlm"]["profile_id"]
        status = await self.setup.apply_routes({"vlm": {"target": "service", "service_id": self.local["id"], "model": "sim-model"}}, services)
        self.assertNotIn(gpt_pid, self.device.ai_profiles, "GPT profile no longer used")
        self.assertIn(user_pid, self.device.ai_profiles, "the user's own profile is untouched")
        self.assertEqual(status["privacy"]["jobs"]["vlm"], "local")
        await self.setup.apply_routes({"vlm": {"target": "cloud"}}, services)
        self.assertEqual(self.device.ai_routes["vlm"]["target_type"], "company_cloud")
        self.assertEqual(set(self.device.ai_profiles), {user_pid})
        self.assertEqual(services.profiles_for(self.setup.device_key), {})

    async def test_all_local_is_private(self):
        services = self.make_services()
        status = await self.setup.apply_routes({c: {"target": "service", "service_id": self.local["id"], "model": "m"}
                                                for c in ("llm", "vlm", "asr", "tts")}, services)
        self.assertEqual(status["privacy"]["level"], "private")

    async def test_validation_happens_before_any_change(self):
        services = self.make_services()
        before = self.device_state()
        grok = services.create("xai", "Grok", api_key=KEY)
        bad = [
            {"tts": {"target": "service", "service_id": grok["id"], "model": "x"}},  # xai has no voice
            {"llm": {"target": "service", "service_id": self.local["id"]}},  # no model
            {"llm": {"target": "service", "service_id": "missing", "model": "x"}},
            {"realtime_llm": {"target": "cloud"}},
            {"llm": {"target": "elsewhere"}},
            {},
        ]
        for routes in bad:
            with self.assertRaises(errors.InvalidRequest, msg=routes):
                await self.setup.apply_routes(routes, services)
        self.assertEqual(self.device_state(), before)
        self.assertFalse(self.setup.applied(), "no backup taken for refused requests")

    async def test_service_test_runs_on_the_device_and_reuses_the_profile(self):
        services = self.make_services()
        first = await self.setup.test_service(self.local["id"], services)
        self.assertTrue(first.ok)
        self.assertEqual(first.models, ["sim-model", "sim-small"])
        await self.setup.test_service(self.local["id"], services)
        self.assertEqual(len(self.device.ai_profiles), 1, "the same profile is updated, not duplicated")
        removed = await self.setup.remove_unused(services)
        self.assertEqual(len(removed), 1, "a tested but unrouted profile is cleaned up")
        self.assertEqual(self.device.ai_profiles, {})


if __name__ == "__main__":
    unittest.main()
