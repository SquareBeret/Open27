# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
#
# Copyright (c) 2026 Square Beret

"""Your own AI model against the simulated device (CR6 validations v1-v5)."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from open27.provider import ProviderSetup
from open27.provider.services import ServiceStore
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

    async def test_privacy_counts_a_job_routed_to_your_app_as_the_apps(self):
        from open27.provider.harness import privacy
        lan = "http://192.168.1.20:8000/v1"
        local_jobs = [{"capability": c, "target": "provider", "base_url": lan} for c in ("asr", "tts", "vlm")]
        app = {"capability": "llm", "target": "provider", "base_url": lan, "is_app": True}
        p = privacy(local_jobs + [app], [], "local_harness")
        self.assertEqual((p["jobs"]["llm"], p["level"]), ("app", "app"))  # not claimed "local" just because of its address
        self.assertEqual(p["background_connections"], "not_controlled")
        mixed = privacy(local_jobs[:2] + [{"capability": "vlm", "target": "company_cloud"}, app], [], "local_harness")
        self.assertEqual(mixed["level"], "partial")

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
        self.assertEqual({k: status["privacy"][k] for k in ("level", "jobs")},
                         {"level": "partial", "jobs": {"asr": "code27", "llm": "local", "tts": "code27", "vlm": "outside",
                                                       "memory": "local"}})  # Memory: same as Language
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
        ]
        for routes in bad:
            with self.assertRaises(errors.InvalidRequest, msg=routes):
                await self.setup.apply_routes(routes, services)
        await self.setup.apply_routes({}, services)  # no jobs: only settles the backend, and only after Open27 applied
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


class NativeRoutingTests(ProviderCase):
    """CR18: conversation mode, the Memory job, route options and privacy covering every route in use."""

    def make_services(self):
        from open27.provider import ServiceStore
        self.services = ServiceStore(Path(self.tmp.name) / "services.json")
        self.local = self.services.create("custom_openai_compatible", "Ollama", base_url=LAN_URL)
        self.bigger = self.services.create("custom_openai_compatible", "Big Ollama", base_url="http://192.168.1.30:11434/v1")
        self.cloud = self.services.create("openai", "GPT", api_key=KEY)
        return self.services

    async def test_applying_keeps_codies_local_brain_ready(self):
        """Saving a profile with its key leaves it untested, and CODIE won't use it until her test passes."""
        services = self.make_services()
        route = {"llm": {"target": "service", "service_id": self.local["id"], "model": "sim-small"}}
        status = await self.setup.apply_routes(route, services)
        self.assertTrue(status["local_harness_ready"])
        self.assertFalse(status["services_ignored"])
        pid = services.profiles_for(self.setup.device_key)[self.local["id"]]
        self.assertEqual(self.device.ai_profiles[pid]["credential_status"], "valid")
        # applying the same thing again doesn't save the profile (which would make it untested)
        self.device.ai_profiles[pid]["display_name"] = "marker"
        await self.setup.apply_routes(route, services)
        self.assertEqual(self.device.ai_profiles[pid]["display_name"], "marker", "unchanged profile not re-saved")
        # untested by something else (e.g. CODIE's Lab page): status says so, and the no-change apply tests it again
        self.device.ai_profiles[pid]["credential_status"] = "untested"
        status = await self.setup.status(services)
        self.assertTrue(status["services_ignored"])
        self.assertEqual(status["services_ignored_reason"], "AI_PROVIDER_CREDENTIAL_UNTESTED")
        status = await self.setup.apply_routes({}, services)
        self.assertFalse(status["services_ignored"])
        # a changed key is sent again
        services.update(self.local["id"], api_key="new-key")
        await self.setup.apply_routes(route, services)
        self.assertEqual(self.device.ai_profile_keys[pid], "new-key")

    async def test_thinking_off_is_kept_by_open27_for_a_relayed_server(self):
        """CODIE's catalog has no "off", so it stays out of her route and the relay sends reasoning_effort none."""
        services = self.make_services()
        relayed = services.create("custom_openai_compatible", "Ollama here", base_url="http://127.0.0.1:11434/v1", relay=True)
        services.set_relay(relayed["id"], "192.168.1.20:11435", 11435)
        route = {"target": "service", "service_id": relayed["id"], "model": "qwen3:14b"}
        status = await self.setup.apply_routes({"llm": {**route, "options": {"reasoning_effort": "off", "max_output_tokens": 800}}}, services)
        self.assertEqual(self.device.ai_routes["llm"]["options_json"], '{"max_output_tokens":800}')
        self.assertTrue(services.get(relayed["id"])["thinking_off"])
        llm = next(r for r in status["routes"] if r["capability"] == "llm")
        self.assertEqual(llm["options"], {"max_output_tokens": 800, "reasoning_effort": "off"})
        effort = next(c for c in llm["controls"] if c["key"] == "reasoning_effort")
        self.assertEqual(effort["choices"][0], "off")
        # a new model without options keeps it; choosing a depth again turns it back on
        await self.setup.apply_routes({"llm": {**route, "model": "qwen3:8b"}}, services)
        self.assertTrue(services.get(relayed["id"])["thinking_off"])
        await self.setup.apply_routes({"llm": {**route, "options": {"reasoning_effort": "low"}}}, services)
        self.assertFalse(services.get(relayed["id"])["thinking_off"])
        self.assertEqual(self.device.ai_routes["llm"]["options_json"], '{"reasoning_effort":"low"}')
        # only a server behind the relay can have it
        with self.assertRaisesRegex(Exception, "relay"):
            await self.setup.apply_routes({"llm": {"target": "service", "service_id": self.local["id"], "model": "m",
                                                   "options": {"reasoning_effort": "off"}}}, services)

    async def test_language_and_memory_keep_their_own_thinking(self):
        services = self.make_services()
        relayed = services.create("custom_openai_compatible", "Ollama here", base_url="http://127.0.0.1:11434/v1", relay=True)
        services.set_relay(relayed["id"], "192.168.1.20:11435", 11435)
        route = {"target": "service", "service_id": relayed["id"], "model": "qwen3:14b"}
        status = await self.setup.apply_routes({"llm": {**route, "options": {"reasoning_effort": "off"}},
                                                "memory": {**route, "options": {"reasoning_effort": "medium"}}}, services)
        settings = services.get(relayed["id"])["job_settings"]
        self.assertEqual(settings, {"llm": {"thinking_off": True}, "memory": {}})
        routes = {r["capability"]: r for r in status["routes"]}
        self.assertEqual(routes["llm"]["options"].get("reasoning_effort"), "off")
        self.assertEqual(routes["memory"]["options"].get("reasoning_effort"), "medium")
        await self.setup.apply_routes({"memory": {**route, "options": {"reasoning_effort": "off"}}}, services)
        self.assertEqual(services.get(relayed["id"])["job_settings"], {"llm": {"thinking_off": True}, "memory": {"thinking_off": True}})

    def full_state(self):
        return (self.device.ai_backend, self.device.ai_architecture,
                {k: {f: v[f] for f in ("target_type", "profile_id", "api_format", "model", "voice", "options_json")}
                 for k, v in self.device.ai_routes.items()}, sorted(self.device.ai_profiles))

    async def test_memory_defaults_to_same_as_language_and_inherits_privacy(self):
        services = self.make_services()
        status = await self.setup.apply_routes({"llm": {"target": "service", "service_id": self.local["id"], "model": "sim-model"}}, services)
        routes = {r["capability"]: r for r in status["routes"]}
        self.assertEqual(routes["memory"]["target"], "conversation")
        self.assertEqual(routes["memory"]["native"], "pipeline_llm")
        self.assertEqual(status["privacy"]["jobs"]["memory"], "local")
        self.assertEqual(status["architecture"], "chained")
        self.assertTrue(status["editable"])
        self.assertEqual(status["architecture_name"], "Speech Pipeline")

    async def test_memory_on_cloud_makes_privacy_partial(self):
        services = self.make_services()
        local = {"target": "service", "service_id": self.local["id"], "model": "sim-model"}
        status = await self.setup.apply_routes({"llm": local, "vlm": local, "asr": local, "tts": local}, services)
        self.assertEqual(status["privacy"]["level"], "private", "memory follows Language, so everything stays local")
        status = await self.setup.apply_routes({"memory": {"target": "cloud"}}, services)
        self.assertEqual(self.device.ai_routes["pipeline_llm"]["target_type"], "company_cloud")
        self.assertEqual(status["privacy"]["level"], "partial")
        self.assertEqual(status["privacy"]["jobs"]["memory"], "code27")
        self.assertIn("memory", status["uses_code27_cloud"])

    async def test_memory_on_its_own_service_then_exact_restore(self):
        services = self.make_services()
        before = self.full_state()
        status = await self.setup.apply_routes({
            "llm": {"target": "service", "service_id": self.local["id"], "model": "sim-small"},
            "memory": {"target": "service", "service_id": self.bigger["id"], "model": "sim-model"}}, services)
        memory = {r["capability"]: r for r in status["routes"]}["memory"]
        self.assertEqual(memory["target"], "provider")
        self.assertEqual(memory["service_name"], "Big Ollama")
        self.assertEqual(self.device.ai_routes["pipeline_llm"]["api_format"], "openai_chat_completions")
        self.assertIn(memory["profile_id"], self.device.ai_profiles, "a profile used only by Memory is kept")
        status = await self.setup.apply_routes({"memory": {"target": "language"}}, services)
        self.assertEqual(self.device.ai_routes["pipeline_llm"]["target_type"], "conversation")
        self.assertNotIn(memory["profile_id"], self.device.ai_profiles, "unused again, so removed")
        await self.setup.restore()
        self.assertEqual(self.full_state(), before)

    async def test_options_are_set_kept_and_cleared_on_purpose(self):
        services = self.make_services()
        await self.setup.apply_routes({"llm": {"target": "service", "service_id": self.local["id"], "model": "sim-model",
                                               "options": {"reasoning_effort": "low", "max_output_tokens": 512}}}, services)
        self.assertEqual(self.device.ai_routes["llm"]["options_json"], '{"reasoning_effort":"low","max_output_tokens":512}')
        status = await self.setup.status(services)
        llm = {r["capability"]: r for r in status["routes"]}["llm"]
        self.assertEqual(llm["options"], {"reasoning_effort": "low", "max_output_tokens": 512})
        self.assertEqual({c["key"] for c in llm["controls"]}, {"max_output_tokens", "reasoning_effort"},
                         "web_search needs the responses format, which Open27 doesn't use for local servers")
        # Same service, new model, no options given: kept
        await self.setup.apply_routes({"llm": {"target": "service", "service_id": self.local["id"], "model": "sim-small"}}, services)
        self.assertIn('"reasoning_effort":"low"', self.device.ai_routes["llm"]["options_json"])
        # Another service: starts without
        await self.setup.apply_routes({"llm": {"target": "service", "service_id": self.bigger["id"], "model": "sim-model"}}, services)
        self.assertEqual(self.device.ai_routes["llm"]["options_json"], "{}")
        # Every write said what the options are
        self.assertTrue(all("options_json" in body for cap, body in self.device.ai_route_writes))

    async def test_invalid_options_are_refused_before_any_write(self):
        services = self.make_services()
        for options in ({"reasoning_effort": "none"}, {"web_search": True}, {"max_output_tokens": 0},
                        {"max_output_tokens": 1.5}, {"temperature": 0.2}):
            with self.subTest(options=options), self.assertRaises(errors.InvalidRequest):
                await self.setup.apply_routes({"llm": {"target": "service", "service_id": self.local["id"], "model": "sim-model",
                                                       "options": options}}, services)
        self.assertEqual(self.device.ai_route_writes, [])
        self.assertFalse(self.setup.applied(), "no backup either: nothing was changed")

    async def test_language_target_is_only_for_memory(self):
        services = self.make_services()
        with self.assertRaises(errors.InvalidRequest):
            await self.setup.apply_routes({"llm": {"target": "language"}}, services)

    async def test_other_conversation_modes_are_read_only(self):
        services = self.make_services()
        self.device.ai_architecture = "live"
        status = await self.setup.status(services)
        self.assertFalse(status["editable"])
        self.assertEqual(status["architecture_name"], "Speech model + reasoning backend")
        self.assertNotIn("memory", {r["capability"] for r in status["routes"]}, "live keeps Memory in live_llm, not stored yet")
        self.assertTrue(any(r["capability"] == "pipeline_llm" for r in status["native_routes"]))
        with self.assertRaises(errors.InvalidRequest) as caught:
            await self.setup.apply_routes({"llm": {"target": "cloud"}}, services)
        self.assertIn("Speech Pipeline", caught.exception.message)
        self.assertEqual(self.device.ai_route_writes, [])
        self.assertFalse(self.setup.applied())

    async def test_restore_puts_options_back_and_removes_added_ones(self):
        services = self.make_services()
        self.device.ai_routes["tts"]["options_json"] = '{"speed":1.5}'  # set by the owner on CODIE's own page
        before = self.full_state()
        await self.setup.apply_routes({"tts": {"target": "service", "service_id": self.cloud["id"], "model": "tts-1"},
                                       "llm": {"target": "service", "service_id": self.local["id"], "model": "sim-model",
                                               "options": {"reasoning_effort": "high"}}}, services)
        self.assertEqual(self.device.ai_routes["tts"]["options_json"], "{}")
        await self.setup.restore()
        self.assertEqual(self.full_state(), before)

    async def test_prompt_settings_are_read_only(self):
        self.device.ai_system_prompt = "Be brief."
        settings = await self.setup.prompt_settings()
        self.assertEqual(settings["system_prompt"], "Be brief.")
        self.assertFalse(settings["sections"]["system_prompt"])
        self.assertTrue(settings["sections"]["memory"])
        self.assertEqual(self.device.ai_prompt_writes, [])


class CatalogChoicesTests(unittest.TestCase):
    def test_controls_per_job_follow_the_format_open27_uses(self):
        from open27.provider import catalog_choices
        from open27.sim import FakeDevice

        choices = {c["id"]: c for c in catalog_choices(FakeDevice().ai_catalog)}
        local = choices["custom_openai_compatible"]["controls"]
        self.assertEqual({c["key"] for c in local["llm"]}, {"max_output_tokens", "reasoning_effort"})
        self.assertEqual(local["memory"], local["llm"])
        self.assertEqual([c["key"] for c in local["tts"]], ["speed"])
        self.assertIn("none", next(c for c in choices["qwen"]["controls"]["llm"] if c["key"] == "reasoning_effort")["choices"])
        self.assertEqual(set(choices["xai"]["controls"]), {"llm", "vlm", "memory"}, "no voice job, so no voice controls")


class JobSettingsStoreTests(unittest.TestCase):
    def store(self):
        folder = tempfile.mkdtemp()
        return ServiceStore(Path(folder) / "services.json")

    def test_sampling_is_set_per_job_validated_and_cleared(self):
        store = self.store()
        sid = store.create("custom_openai_compatible", "Ollama", base_url="http://127.0.0.1:11434/v1", relay=True)["id"]
        s = store.update(sid, job_settings={"llm": {"temperature": 0.7, "top_p": 0.8, "presence_penalty": 1.5}})
        self.assertEqual(s["job_settings"], {"llm": {"temperature": 0.7, "top_p": 0.8, "presence_penalty": 1.5}, "memory": {}})
        self.assertNotIn("speakable_replies", s)  # one Open27 setting since CR26
        s = store.update(sid, job_settings={"llm": {"temperature": None}, "memory": {"temperature": 0.3}})
        self.assertEqual(s["job_settings"], {"llm": {"top_p": 0.8, "presence_penalty": 1.5}, "memory": {"temperature": 0.3}})
        for bad in ({"llm": {"temperature": 3}}, {"llm": {"top_k": 20}}, {"vision": {}}, {"llm": {"top_p": True}}):
            with self.subTest(bad=bad), self.assertRaises(errors.InvalidRequest):
                store.update(sid, job_settings=bad)

    def test_only_relayed_services_have_them(self):
        store = self.store()
        sid = store.create("xai", "Grok")["id"]
        self.assertEqual(store.get(sid)["job_settings"], {"llm": {}, "memory": {}})
        with self.assertRaises(errors.InvalidRequest):
            store.update(sid, job_settings={"llm": {"temperature": 0.7}})

    def test_legacy_speakable_is_read_once_and_removed(self):
        store = self.store()
        a = store.create("custom_openai_compatible", "Ollama", base_url="http://127.0.0.1:11434/v1", relay=True)["id"]
        b = store.create("custom_openai_compatible", "LM Studio", base_url="http://127.0.0.1:1234/v1", relay=True)["id"]
        store.create("xai", "Grok")
        data = store._load()
        data["services"][a]["speakable_replies"] = False  # as saved before CR26; b never set it
        store._write(data)
        self.assertEqual(sorted(store.take_legacy_speakable()), [False, True])  # relayed services only
        self.assertNotIn("speakable_replies", store._load()["services"][a])
        self.assertEqual(sorted(store.take_legacy_speakable()), [True, True], "the old field is gone")

    def test_a_service_saved_with_one_thinking_off_reads_as_both_jobs(self):
        store = self.store()
        sid = store.create("custom_openai_compatible", "Ollama", base_url="http://127.0.0.1:11434/v1", relay=True)["id"]
        data = json.loads(store.path.read_text())
        del data["services"][sid]["job_settings"]
        data["services"][sid]["thinking_off"] = True
        store.path.write_text(json.dumps(data))
        both = {"llm": {"thinking_off": True}, "memory": {"thinking_off": True}}
        self.assertEqual(store.get(sid)["job_settings"], both)
        self.assertEqual(store.update(sid, name="Ollama 2")["job_settings"], both)
        self.assertNotIn("thinking_off", json.loads(store.path.read_text())["services"][sid])
