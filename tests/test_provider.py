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
        self.assertEqual(self.device.ai_backend, "cloud", "llm-only routing doesn't need local_harness")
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

    async def test_unreachable_server_hint_mentions_listening_on_the_network(self):
        profile = await self.setup.save_profile("custom_openai_compatible", base_url="http://unreachable.lan:11434/v1")
        result = await self.setup.test_profile(profile["id"])
        self.assertFalse(result.ok)
        self.assertIn("i/o timeout", result.error)
        self.assertIn("OLLAMA_HOST=0.0.0.0", result.hint)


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


if __name__ == "__main__":
    unittest.main()
