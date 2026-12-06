# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
#
# Copyright (c) 2026 Square Beret

"""Host API, service and CLI against simulated devices (CR5 validations v1-v4)."""

from __future__ import annotations

import asyncio
import base64
import json
import os
import tempfile
import unittest
from pathlib import Path

from starlette.testclient import TestClient

from open27 import cli
from open27.credentials import CredentialStore
from open27.diagnostics import tone
from open27.host.api import Device
from open27.host.server import Service, create_app
from open27.provider.services import ServiceStore
from open27.settings import Settings
from open27.sim import FakeDevice
from open27.transport import discovery
from open27.transport.client import DeviceClient


class Rig:
    """Two simulated devices plus a temp credential store and settings."""

    def __init__(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.store = CredentialStore(root / "credentials.json")
        self.settings = Settings(root / "service.json")
        self.devices = {"codie-a.test": FakeDevice(device_id="dev-a"), "codie-b.test": FakeDevice(device_id="dev-b")}
        self.by_id = {d.device_id: d for d in self.devices.values()}

    def client(self, host: str, port: int) -> DeviceClient:
        return DeviceClient(host, port, transport=self.devices[host].transport())

    def device(self, creds) -> Device:
        fake = self.by_id[creds.device_id]
        return Device(creds, transport=fake.transport(), events_connect=fake.events.connect,
                      proactive_backup_dir=self.tmp.name)

    async def discover(self):
        return [discovery.DiscoveredDevice(h, 8081, name="CODIE", logged_in=True, source="mdns",
                                           properties={"version": "261125204"}) for h in self.devices]

    def service(self) -> Service:
        return Service(store=self.store, settings=self.settings, device_factory=self.device, client_factory=self.client,
                       discover=self.discover, allowed_hosts={"testserver", "127.0.0.1", "localhost"})

    def close(self) -> None:
        self.tmp.cleanup()


class ServiceCase(unittest.TestCase):
    def setUp(self):
        self.rig = Rig()
        self.app = create_app(self.rig.service())
        self.http = TestClient(self.app)
        self.http.__enter__()
        self.auth = {"Authorization": f"Bearer {self.rig.settings.token}"}

    def tearDown(self):
        self.http.__exit__(None, None, None)
        self.rig.close()

    def pair(self, host: str) -> str:
        r = self.http.post("/v1/pairing", json={"host": host, "port": 8081}, headers=self.auth)
        self.assertEqual(r.status_code, 200, r.text)
        code = self.rig.devices[host].displayed_code
        r = self.http.post(f"/v1/pairing/{r.json()['pairing_id']}/confirm", json={"code": code}, headers=self.auth)
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()["device"]["device_id"]

    def cmd(self, device_id: str, command: str, params=None, cid=None):
        r = self.http.post(f"/v1/devices/{device_id}/commands",
                           json={"command": command, "params": params or {}, "correlation_id": cid}, headers=self.auth)
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()


class SecurityTests(ServiceCase):
    def test_token_required_and_health_open(self):
        self.assertEqual(self.http.get("/v1/health").status_code, 200)
        self.assertEqual(self.http.get("/v1/devices").status_code, 401)
        self.assertEqual(self.http.get("/v1/devices", headers={"Authorization": "Bearer wrong"}).status_code, 401)
        self.assertEqual(self.http.get("/v1/devices", headers=self.auth).status_code, 200)

    def test_unexpected_host_header_is_refused(self):
        r = self.http.get("/v1/devices", headers={**self.auth, "Host": "evil.example"})
        self.assertEqual(r.status_code, 421)

    def test_no_cors_and_token_only_embedded_for_local_pages(self):
        r = self.http.get("/v1/health", headers={"Origin": "https://evil.example"})
        self.assertNotIn("access-control-allow-origin", {k.lower() for k in r.headers})
        page = self.http.get("/").text  # TestClient's peer is "testclient", not loopback
        self.assertNotIn(self.rig.settings.token, page)

    def test_page_assets_carry_the_build_so_updates_are_not_cached(self):
        page = self.http.get("/")
        self.assertEqual(page.headers["cache-control"], "no-store")
        for asset in ("app.js", "theme.css", "fonts.css"):
            self.assertRegex(page.text, rf'"{asset}\?v=[0-9a-f]+"')
            self.assertEqual(self.http.get(f"/{asset}?v=anything").status_code, 200)

    def test_fonts_are_bundled_not_fetched(self):
        page = self.http.get("/").text
        self.assertNotIn("fonts.googleapis", page)
        css = self.http.get("/fonts.css").text
        files = set(__import__("re").findall(r"url\(fonts/([^)]+)\)", css))
        self.assertEqual(len(files), 10)
        for name in files:
            r = self.http.get(f"/fonts/{name}")
            self.assertEqual(r.status_code, 200, name)
            self.assertTrue(r.content.startswith(b"wOF2"), name)

    def test_lan_mode_still_requires_the_token(self):
        svc = self.rig.service()
        svc.lan = True
        with TestClient(create_app(svc)) as http:
            self.assertEqual(http.get("/v1/devices", headers={"Host": "192.168.1.9:2727"}).status_code, 401)
            self.assertEqual(http.get("/v1/devices", headers={**self.auth, "Host": "192.168.1.9:2727"}).status_code, 200)


class ParityTests(ServiceCase):
    def test_service_and_library_give_identical_results(self):
        device_id = self.pair("codie-a.test")
        wav = base64.b64encode(tone()).decode()
        scenarios = [
            ("voice.capture", {"seconds": 0}),
            ("voice.play", {"audio_base64": wav, "content_type": "audio/wav"}),
            ("expression.test", {"key": "happy", "seconds": 0}),
            ("expression.test", {"key": "aa", "seconds": 0}),
            ("screen.brightness", {"level": 101}),
            ("animation.find", {"context": "talk"}),
            ("no.such.command", {}),
        ]

        async def library(name, params, cid):
            async with self.rig.device(self.rig.store.get(device_id)) as device:
                return (await device.command(name, params, correlation_id=cid)).to_dict()

        for i, (name, params) in enumerate(scenarios):
            via_service = self.cmd(device_id, name, params, cid=f"svc-{i}")
            via_library = asyncio.run(library(name, params, f"lib-{i}"))
            for result in (via_service, via_library):
                result.pop("correlation_id")
                if isinstance(result.get("data"), dict):
                    result["data"].pop("session_id", None)
                    result["data"].pop("session", None)
                    result["data"].pop("audio_base64", None)
            self.assertEqual(via_service, via_library, name)
            self.assertIn(via_service["state"], {"completed", "failed", "accepted", "cancelled", "unknown"})

    def test_correlation_id_round_trips(self):
        device_id = self.pair("codie-a.test")
        self.assertEqual(self.cmd(device_id, "device.state", cid="op-42")["correlation_id"], "op-42")


class ProviderServiceTests(ServiceCase):
    def test_connect_apply_and_restore_through_the_service(self):
        device_id = self.pair("codie-a.test")
        fake = self.rig.by_id[device_id]
        base = f"/v1/devices/{device_id}/provider"
        cat = self.http.get(base + "/catalog", headers=self.auth).json()
        self.assertEqual(cat["providers"][0]["id"], "custom_openai_compatible", "local servers first")
        self.assertEqual(cat["providers"][0]["key"], "optional")
        self.assertTrue(cat["providers"][0]["local_server"])
        # Qwen also has an editable address on the real device and sorts earlier by name, but it isn't a local server
        qwen = next(p for p in cat["providers"] if p["id"] == "qwen")
        self.assertTrue(qwen["editable_base_url"])
        self.assertFalse(qwen["local_server"])
        self.assertEqual(qwen["key"], "required")
        self.assertEqual([p["id"] for p in cat["providers"] if p["local_server"]], ["custom_openai_compatible"])
        self.assertIn("this_computer", cat)

        bad = self.http.post(base + "/profile", json={"provider_id": "custom_openai_compatible",
                                                      "base_url": "http://localhost:11434/v1"}, headers=self.auth).json()
        self.assertFalse(bad["test"]["ok"])
        self.assertIn("network address", bad["test"]["hint"])

        r = self.http.post(base + "/profile", json={"provider_id": "custom_openai_compatible", "api_key": "sk-secret",
                                                    "base_url": "http://192.168.1.20:11434/v1"}, headers=self.auth)
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertNotIn("sk-secret", r.text)
        self.assertEqual(body["profile"]["id"], bad["profile"]["id"], "Open27 reuses its own profile")
        self.assertEqual(body["test"]["models"], ["sim-model", "sim-small"])

        status = self.http.post(base + "/apply", json={"profile_id": body["profile"]["id"], "model": "sim-model"},
                                headers=self.auth).json()
        self.assertTrue(status["applied"])
        self.assertEqual(sorted(status["uses_code27_cloud"]), ["asr", "tts", "vlm"])
        self.assertEqual(fake.ai_routes["llm"]["target_type"], "provider")
        self.assertNotIn("sk-secret", self.http.get(base, headers=self.auth).text)

        restored = self.http.post(base + "/restore", headers=self.auth).json()
        self.assertTrue(restored["restored"])
        self.assertFalse(restored["applied"])
        self.assertEqual(fake.ai_routes["llm"]["target_type"], "company_cloud")
        self.assertEqual(fake.ai_profiles, {})

    def test_apply_needs_profile_and_model(self):
        device_id = self.pair("codie-a.test")
        r = self.http.post(f"/v1/devices/{device_id}/provider/apply", json={"model": "x"}, headers=self.auth)
        self.assertEqual(r.status_code, 400)



class RoutingServiceTests(ServiceCase):
    """CR7: saved services, per-job routing and who's in charge through the service."""

    def test_services_crud_never_echoes_the_key(self):
        r = self.http.post("/v1/services", json={"provider_id": "openai", "name": "GPT", "api_key": "sk-hidden"}, headers=self.auth)
        self.assertEqual(r.status_code, 201, r.text)
        self.assertNotIn("sk-hidden", r.text)
        sid = r.json()["id"]
        self.assertTrue(r.json()["has_key"])
        listed = self.http.get("/v1/services", headers=self.auth)
        self.assertNotIn("sk-hidden", listed.text)
        self.assertEqual([s["name"] for s in listed.json()["services"]], ["GPT"])
        r = self.http.put(f"/v1/services/{sid}", json={"name": "GPT-4", "api_key": "sk-new"}, headers=self.auth)
        self.assertEqual(r.json()["name"], "GPT-4")
        self.assertNotIn("sk-new", r.text)
        self.assertEqual(self.http.put(f"/v1/services/{sid}", json={"provider_id": "xai"}, headers=self.auth).status_code, 400)
        self.assertEqual(self.http.post("/v1/services", json={"name": "x"}, headers=self.auth).status_code, 400)
        self.assertEqual(self.http.delete(f"/v1/services/{sid}", headers=self.auth).json(), {"deleted": True})
        self.assertEqual(self.http.delete(f"/v1/services/{sid}", headers=self.auth).status_code, 404)
        # stored next to the pairing credentials, not in the user's real config folder
        self.assertTrue((Path(self.rig.tmp.name) / "services.json").exists())

    def test_a_job_routed_to_your_app_shows_as_the_apps(self):
        device_id = self.pair("codie-a.test")
        app = self.http.post("/v1/services", json={"provider_id": "custom_openai_compatible", "name": "My app", "is_app": True,
                                                   "base_url": "http://192.168.1.20:8000/v1"}, headers=self.auth).json()
        r = self.http.post(f"/v1/devices/{device_id}/routing", json={"routes": {
            "llm": {"target": "service", "service_id": app["id"], "model": "sim-model"}}}, headers=self.auth)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["privacy"]["jobs"]["llm"], "app")

    def test_agent_message_options_are_logged(self):
        device_id = self.pair("codie-a.test")
        r = self.http.post(f"/v1/devices/{device_id}/commands", json={"command": "agent.message", "params": {
            "text": "[App] remember this", "retention": "chat", "tools": "all"}}, headers=self.auth)
        self.assertEqual(r.json()["state"], "completed", r.text)
        log = self.http.get("/v1/log", headers=self.auth).json()
        entries = log["entries"] if isinstance(log, dict) else log
        self.assertTrue(any("kept (chat)" in e["message"] and "tools allowed" in e["message"] for e in entries), entries)

    def test_test_apply_mixed_routes_and_restore(self):
        device_id = self.pair("codie-a.test")
        fake = self.rig.by_id[device_id]
        local = self.http.post("/v1/services", json={"provider_id": "custom_openai_compatible", "name": "Ollama",
                                                     "base_url": "http://192.168.1.20:11434/v1"}, headers=self.auth).json()
        gpt = self.http.post("/v1/services", json={"provider_id": "openai", "name": "GPT", "api_key": "sk-hidden"},
                             headers=self.auth).json()
        t = self.http.post(f"/v1/devices/{device_id}/services/{local['id']}/test", headers=self.auth).json()
        self.assertTrue(t["test"]["ok"])
        self.assertEqual(t["test"]["models"], ["sim-model", "sim-small"])

        r = self.http.post(f"/v1/devices/{device_id}/routing", json={"routes": {
            "llm": {"target": "service", "service_id": local["id"], "model": "sim-model"},
            "vlm": {"target": "service", "service_id": gpt["id"], "model": "gpt-vision"}}}, headers=self.auth)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertNotIn("sk-hidden", r.text)
        body = r.json()
        self.assertEqual(body["privacy"]["level"], "partial")
        self.assertEqual({x["capability"]: x["service_name"] for x in body["routes"]}["vlm"], "GPT")
        self.assertEqual(len(fake.ai_profiles), 2)
        status = self.http.get(f"/v1/devices/{device_id}/routing", headers=self.auth).json()
        self.assertEqual(status["privacy"]["jobs"]["llm"], "local")
        self.assertIn(status["in_charge"], ("codie", "app"))

        bad = self.http.post(f"/v1/devices/{device_id}/routing", json={"routes": {"tts": {"target": "nowhere"}}}, headers=self.auth)
        self.assertEqual(bad.status_code, 400)

        restored = self.http.post(f"/v1/devices/{device_id}/provider/restore", headers=self.auth).json()
        self.assertTrue(restored["restored"])
        self.assertEqual(fake.ai_profiles, {})
        self.assertEqual(restored["privacy"]["level"], "code27")
        self.assertEqual(self.rig.service().services.profiles_for(device_id), {})

    def test_who_is_in_charge_switches_proactive_and_mode(self):
        device_id = self.pair("codie-a.test")
        fake = self.rig.by_id[device_id]
        r = self.http.put(f"/v1/devices/{device_id}/in-charge", json={"who": "app"}, headers=self.auth).json()
        self.assertEqual(r, {"in_charge": "app", "mode": "body", "proactive_suspended": True, "lease": None})
        self.assertFalse(fake.proactive["enabled"])
        r = self.http.put(f"/v1/devices/{device_id}/in-charge", json={"who": "codie"}, headers=self.auth).json()
        self.assertEqual(r, {"in_charge": "codie", "mode": "provider", "proactive_suspended": False, "lease": None})
        self.assertTrue(fake.proactive["enabled"])
        self.assertEqual(self.http.put(f"/v1/devices/{device_id}/in-charge", json={"who": "me"}, headers=self.auth).status_code, 400)


class NativeRoutingServiceTests(ServiceCase):
    """CR18: Memory, route options, conversation mode and read-only prompt settings through the service."""

    def test_memory_and_options_through_the_service(self):
        device_id = self.pair("codie-a.test")
        fake = self.rig.by_id[device_id]
        local = self.http.post("/v1/services", json={"provider_id": "custom_openai_compatible", "name": "Ollama",
                                                     "base_url": "http://192.168.1.20:11434/v1"}, headers=self.auth).json()
        catalog = self.http.get(f"/v1/devices/{device_id}/provider/catalog", headers=self.auth).json()
        entry = next(c for c in catalog["providers"] if c["id"] == "custom_openai_compatible")
        self.assertIn("reasoning_effort", {c["key"] for c in entry["controls"]["memory"]})
        r = self.http.post(f"/v1/devices/{device_id}/routing", json={"routes": {
            "llm": {"target": "service", "service_id": local["id"], "model": "sim-small", "options": {"reasoning_effort": "low"}},
            "memory": {"target": "cloud"}}}, headers=self.auth)
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        routes = {x["capability"]: x for x in body["routes"]}
        self.assertEqual(routes["llm"]["options"], {"reasoning_effort": "low"})
        self.assertEqual(routes["memory"]["target"], "company_cloud")
        self.assertEqual(body["privacy"]["jobs"]["memory"], "code27")
        self.assertEqual(routes["llm"]["evidence"], {"observable": False}, "not relayed, so Open27 can't see its traffic")
        bad = self.http.post(f"/v1/devices/{device_id}/routing", json={"routes": {
            "llm": {"target": "service", "service_id": local["id"], "model": "sim-small", "options": {"reasoning_effort": "none"}}}},
            headers=self.auth)
        self.assertEqual(bad.status_code, 400)
        r = self.http.post(f"/v1/devices/{device_id}/routing", json={"routes": {"memory": {"target": "language"}}}, headers=self.auth)
        self.assertEqual(fake.ai_routes["pipeline_llm"]["target_type"], "conversation")

    def test_other_modes_are_refused_with_a_reason(self):
        device_id = self.pair("codie-a.test")
        self.rig.by_id[device_id].ai_architecture = "realtime"
        status = self.http.get(f"/v1/devices/{device_id}/routing", headers=self.auth).json()
        self.assertFalse(status["editable"])
        self.assertEqual(status["architecture_name"], "Unified speech model")
        r = self.http.post(f"/v1/devices/{device_id}/routing", json={"routes": {"llm": {"target": "cloud"}}}, headers=self.auth)
        self.assertEqual(r.status_code, 400)
        self.assertIn("Speech Pipeline", r.json()["error"]["message"])

    def test_putting_everything_back_also_hands_control_back_to_codie(self):
        device_id = self.pair("codie-a.test")
        self.http.post(f"/v1/devices/{device_id}/routing", json={"routes": {"llm": {"target": "cloud"}, "memory": {"target": "cloud"}}},
                       headers=self.auth)
        self.assertEqual(self.http.put(f"/v1/devices/{device_id}/in-charge", json={"who": "app"}, headers=self.auth).status_code, 200)
        body = self.http.post(f"/v1/devices/{device_id}/provider/restore", headers=self.auth).json()
        self.assertEqual(body["in_charge"], "codie")
        self.assertFalse(body["proactive_suspended"])
        self.assertEqual(self.http.get(f"/v1/devices/{device_id}/routing", headers=self.auth).json()["in_charge"], "codie")

    def test_prompt_settings_are_readable_and_never_written(self):
        device_id = self.pair("codie-a.test")
        fake = self.rig.by_id[device_id]
        body = self.http.get(f"/v1/devices/{device_id}/prompt-settings", headers=self.auth).json()
        self.assertEqual(body["system_prompt"], "")
        self.assertTrue(body["sections"]["history"])
        self.assertEqual(self.http.put(f"/v1/devices/{device_id}/prompt-settings", json={"history": False},
                                       headers=self.auth).status_code, 405)
        self.assertEqual(fake.ai_prompt_writes, [])

    def test_relay_evidence_pairs_requests_with_replies(self):
        svc = self.app.state.service
        svc.note_evidence("s1", {"phase": "send", "operation_id": "op1", "request_kind": "memory", "reasoning_effort": "low",
                                 "max_tokens": 256, "model": "qwen3:14b"})
        svc.note_evidence("s1", {"phase": "receive", "operation_id": "op1", "finish_reason": "stop", "tool_calls": 0,
                                 "content_chars": 2, "reasoning_chars": 1800, "status_code": 200})
        svc.note_evidence("s1", {"phase": "receive", "operation_id": "unknown", "reasoning_chars": 5})
        entry = svc.relay_evidence["s1"]["memory"]
        self.assertEqual(entry["sent"], {"reasoning_effort": "low", "max_tokens": 256})
        self.assertEqual(entry["reply"]["reasoning_chars"], 1800)
        self.assertNotIn("conversation", svc.relay_evidence["s1"])

    def test_cleanup_repair_and_sampling_are_kept_as_evidence(self):
        svc = self.app.state.service
        svc.note_evidence("s1", {"phase": "send", "operation_id": "op2", "request_kind": "conversation",
                                 "sampling_set": True, "temperature": 0.7, "top_p": 0.8})
        svc.note_evidence("s1", {"kind": "relay", "phase": "cleanup", "removed_chars": 4})
        svc.note_evidence("s1", {"kind": "adapter", "phase": "receive", "status": "missing_fields_filled",
                                 "tool": "context_apply_memory_actions"})
        evidence = svc.relay_evidence["s1"]
        self.assertEqual(evidence["conversation"]["sent"], {"sampling_set": True, "temperature": 0.7, "top_p": 0.8})
        self.assertEqual(evidence["conversation"]["cleaned"]["removed_chars"], 4)
        self.assertEqual(evidence["memory"]["repair"]["outcome"], "missing_fields_filled")

    def test_relay_options_follow_each_jobs_settings(self):
        svc = self.app.state.service
        sid = svc.services.create("custom_openai_compatible", "Ollama", base_url="http://127.0.0.1:11434/v1", relay=True,
                                  job_settings={"llm": {"thinking_off": True, "temperature": 0.7},
                                                "memory": {"temperature": 0.2}})["id"]
        self.assertEqual(svc._request_options(sid), {"speakable": True, "llm": {"temperature": 0.7, "reasoning_effort": "none"},
                                                     "memory": {"temperature": 0.2}})
        body = self.http.put(f"/v1/services/{sid}", json={"speakable_replies": False,
                                                            "job_settings": {"memory": {"thinking_off": True}}},
                               headers=self.auth)
        self.assertEqual(body.status_code, 200, body.text)
        self.assertEqual(svc._request_options(sid)["memory"], {"temperature": 0.2, "reasoning_effort": "none"})
        self.assertFalse(svc._request_options(sid)["speakable"], "the old service field still sets the one switch")
        self.assertFalse(svc.settings.speakable_replies)
        bad = self.http.put(f"/v1/services/{sid}", json={"job_settings": {"llm": {"temperature": 9}}}, headers=self.auth)
        self.assertEqual(bad.status_code, 400)

    def test_settings_carry_speakable_and_repair_with_defaults_on(self):
        body = self.http.get("/v1/settings", headers=self.auth).json()
        self.assertTrue(body["speakable_replies"])
        self.assertTrue(body["repair_responses"], "repair is on until the owner turns it off (CR26)")
        self.assertEqual(self.http.get("/v1/settings").status_code, 401)
        bad = self.http.put("/v1/settings", json={"speakable_replies": "no", "auto_fallback": True}, headers=self.auth)
        self.assertEqual(bad.status_code, 400)
        self.assertFalse(self.http.get("/v1/settings", headers=self.auth).json()["auto_fallback"], "nothing written on a bad body")
        body = self.http.put("/v1/settings", json={"speakable_replies": False, "repair_responses": False}, headers=self.auth).json()
        self.assertFalse(body["speakable_replies"])
        self.assertFalse(body["repair_responses"])
        self.assertFalse(self.http.get("/v1/comms", headers=self.auth).json()["repair"], "the relay's repair follows the setting")
        svc = self.app.state.service
        sid = svc.services.create("custom_openai_compatible", "Ollama", base_url="http://127.0.0.1:11434/v1", relay=True)["id"]
        self.assertFalse(svc._request_options(sid)["speakable"])

    def test_traffic_capture_switch_review_and_delete(self):
        self.assertEqual(self.http.get("/v1/capture").status_code, 401)
        body = self.http.get("/v1/capture", headers=self.auth).json()
        self.assertFalse(body["enabled"], "traffic capture is off until the owner turns it on (CR24)")
        self.assertEqual(self.http.put("/v1/capture", json={"enabled": "yes"}, headers=self.auth).status_code, 400)
        self.assertEqual(self.http.put("/v1/capture", json={"enabled": True, "x": 1}, headers=self.auth).status_code, 400)
        self.assertTrue(self.http.put("/v1/capture", json={"enabled": True}, headers=self.auth).json()["enabled"])
        capture = self.app.state.service.capture
        capture.record("c1", "open", b"peer 127.0.0.1")
        capture.record("c1", "from_codie", b'POST / HTTP/1.1\r\n\r\n{"messages":[{"role":"user","content":"hello there"}]}')
        page = self.http.get("/v1/capture/review", headers=self.auth).json()["html"]
        self.assertIn("hello there", page)
        self.assertEqual(self.http.get("/v1/capture/review?day=bad", headers=self.auth).status_code, 400)
        gone = self.http.delete("/v1/capture", headers=self.auth).json()
        self.assertEqual(gone["deleted_files"], 1)
        self.assertEqual(gone["bytes"], 0)
        self.assertFalse(self.http.put("/v1/capture", json={"enabled": False}, headers=self.auth).json()["enabled"])


class RelayServiceTests(ServiceCase):
    """CR9: a relayed service (server on this computer only) through the service."""

    def setUp(self):
        super().setUp()
        from open27.host import server
        self.server_mod = server
        self.saved_toward = server.address_toward
        server.address_toward = lambda host: "127.0.0.1"  # "this computer's address on CODIE's network" in the test

    def tearDown(self):
        self.server_mod.address_toward = self.saved_toward
        super().tearDown()

    def test_relayed_service_test_apply_restore_and_delete(self):
        device_id = self.pair("codie-a.test")
        fake = self.rig.by_id[device_id]
        fake.unreachable_hosts = ["unreachable"]  # the simulator otherwise treats 127.0.0.1 as CODIE itself
        svc = self.app.state.service
        r = self.http.post("/v1/services", json={"provider_id": "custom_openai_compatible", "name": "Ollama",
                                                 "base_url": "http://127.0.0.1:11434/v1", "relay": True}, headers=self.auth)
        self.assertEqual(r.status_code, 201, r.text)
        sid = r.json()["id"]
        self.assertTrue(r.json()["relay"])
        t = self.http.post(f"/v1/devices/{device_id}/services/{sid}/test", headers=self.auth).json()
        self.assertTrue(t["test"]["ok"], t)
        port = svc.relays.get(sid).listen_port
        self.assertEqual(t["service"]["relay_address"], f"127.0.0.1:{port}")
        profile = next(iter(fake.ai_profiles.values()))
        self.assertEqual(profile["base_url"], f"http://127.0.0.1:{port}/v1")  # CODIE gets the relay, not the local address

        body = self.http.post(f"/v1/devices/{device_id}/routing", json={"routes": {
            "llm": {"target": "service", "service_id": sid, "model": "sim-model"}}}, headers=self.auth).json()
        self.assertTrue(body["needs_open27"])
        self.assertIn(sid, body["relays"])
        self.assertTrue(next(x for x in body["routes"] if x["capability"] == "llm")["relay"])
        self.assertEqual(body["privacy"]["jobs"]["llm"], "local")

        # the background refresh starts a relay that's missing (as after a restart)
        self.http.portal.call(svc.relays.close, sid)
        self.http.portal.call(svc.refresh_relays)
        self.assertIsNotNone(svc.relays.get(sid))

        restored = self.http.post(f"/v1/devices/{device_id}/provider/restore", headers=self.auth).json()
        self.assertTrue(restored["restored"])
        self.assertIsNone(svc.relays.get(sid))  # nothing uses it any more
        self.assertIsNone(svc.services.get(sid).get("relay_address"))

        self.http.post(f"/v1/devices/{device_id}/services/{sid}/test", headers=self.auth)
        self.assertIsNotNone(svc.relays.get(sid))
        self.http.delete(f"/v1/services/{sid}", headers=self.auth)
        self.assertIsNone(svc.relays.get(sid))

    def test_ollama_without_v1_or_key_still_works(self):
        """As saved from the page in the first CR9 run: address without /v1, no key (CODIE demands one)."""
        device_id = self.pair("codie-a.test")
        fake = self.rig.by_id[device_id]
        fake.unreachable_hosts = ["unreachable"]
        r = self.http.post("/v1/services", json={"provider_id": "custom_openai_compatible", "name": "Ollama",
                                                 "base_url": "http://127.0.0.1:11434", "relay": True}, headers=self.auth).json()
        self.assertEqual(r["base_url"], "http://127.0.0.1:11434/v1")
        self.assertFalse(r["has_key"])
        t = self.http.post(f"/v1/devices/{device_id}/services/{r['id']}/test", headers=self.auth).json()
        self.assertTrue(t["test"]["ok"], t)
        profile = next(iter(fake.ai_profiles.values()))
        self.assertTrue(profile["base_url"].endswith("/v1"))
        self.assertTrue(profile["has_credential"])  # the placeholder key

    def test_relay_needs_an_address(self):
        r = self.http.post("/v1/services", json={"provider_id": "custom_openai_compatible", "name": "x", "relay": True},
                           headers=self.auth)
        self.assertEqual(r.status_code, 400)

    def test_reachability_endpoint(self):
        r = self.http.post("/v1/reachability", json={"base_url": "http://127.0.0.1:9/v1"}, headers=self.auth)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual((r.json()["local"], r.json()["suggest_relay"]), (False, False))
        self.assertEqual(self.http.post("/v1/reachability", json={}, headers=self.auth).status_code, 400)

    def test_autostart_endpoints(self):
        from open27 import shortcut
        saved = shortcut.autostart_path
        target = Path(self.rig.tmp.name) / "startup" / ("Open27.lnk" if os.name == "nt" else "open27.desktop")
        shortcut.autostart_path = lambda: target
        try:
            self.assertEqual(self.http.get("/v1/autostart", headers=self.auth).json(), {"enabled": False})
            self.assertEqual(self.http.put("/v1/autostart", json={"enabled": True}, headers=self.auth).json(), {"enabled": True})
            self.assertTrue(target.exists())
            self.assertEqual(self.http.get("/v1/autostart", headers=self.auth).json(), {"enabled": True})
            self.http.put("/v1/autostart", json={"enabled": False}, headers=self.auth)
            self.assertFalse(target.exists())
            self.assertEqual(self.http.put("/v1/autostart", json={"enabled": "yes"}, headers=self.auth).status_code, 400)
        finally:
            shortcut.autostart_path = saved


class SpeakableMigrationTests(unittest.TestCase):
    """CR26: Speakable replies moved from each relayed service to one Open27 setting."""

    def migrate(self, stored):
        rig = Rig()
        self.addCleanup(rig.close)
        services = ServiceStore(Path(rig.tmp.name) / "services.json")
        for i, value in enumerate(stored):
            sid = services.create("custom_openai_compatible", f"Server {i}", base_url=f"http://127.0.0.1:{1000 + i}/v1",
                                  relay=True)["id"]
            if value is not None:
                data = services._load()
                data["services"][sid]["speakable_replies"] = value
                services._write(data)
        service = rig.service()
        service.monitor.close()  # stop its writer thread before the folder is removed
        return rig.settings.speakable_replies, services

    def test_off_only_when_every_relayed_service_had_it_off(self):
        self.assertFalse(self.migrate([False, False])[0])
        self.assertTrue(self.migrate([False, None])[0])
        self.assertTrue(self.migrate([False, True])[0])
        self.assertTrue(self.migrate([])[0])

    def test_runs_once(self):
        on, services = self.migrate([False])
        self.assertFalse(on)
        self.assertEqual(services.take_legacy_speakable(), [True], "the old field was removed")


class ConfigurationServiceTests(ServiceCase):
    def test_configurations_endpoints(self):
        sid = self.http.post("/v1/services", json={"provider_id": "openai", "name": "GPT", "api_key": "sk-hidden"},
                             headers=self.auth).json()["id"]
        body = {"name": "Grok evenings", "orchestrator": "codie",
                "routes": {"llm": {"target": "service", "service_id": sid, "model": "gpt-4.1-mini"}, "tts": {"target": "cloud"}}}
        r = self.http.post("/v1/configurations", json=body, headers=self.auth)
        self.assertEqual(r.status_code, 201, r.text)
        cid = r.json()["id"]
        listed = self.http.get("/v1/configurations", headers=self.auth)
        self.assertNotIn("sk-hidden", listed.text)
        self.assertEqual(listed.json()["configurations"][0]["routes"]["llm"]["model"], "gpt-4.1-mini")
        self.assertEqual(self.http.post("/v1/configurations", json={"name": "x"}, headers=self.auth).status_code, 400)
        self.http.delete(f"/v1/services/{sid}", headers=self.auth)
        self.assertIn("llm", self.http.get("/v1/configurations", headers=self.auth).json()["configurations"][0]["problems"])
        self.assertEqual(self.http.delete(f"/v1/configurations/{cid}", headers=self.auth).json(), {"deleted": True})
        self.assertEqual(self.http.delete(f"/v1/configurations/{cid}", headers=self.auth).status_code, 404)


class DevicesTests(ServiceCase):
    def test_two_devices_independently(self):
        a, b = self.pair("codie-a.test"), self.pair("codie-b.test")
        listed = {d["device_id"]: d for d in self.http.get("/v1/devices", headers=self.auth).json()["devices"]}
        self.assertEqual(set(listed), {"dev-a", "dev-b"})
        self.assertTrue(all(d["online"] for d in listed.values()))
        self.cmd(a, "screen.brightness", {"level": 10})
        self.cmd(b, "screen.brightness", {"level": 90})
        self.assertEqual(self.rig.by_id["dev-a"].brightness["level"], 10)
        self.assertEqual(self.rig.by_id["dev-b"].brightness["level"], 90)
        self.assertTrue(self.http.delete(f"/v1/devices/{a}", headers=self.auth).json()["removed"])
        self.assertEqual([d["device_id"] for d in self.http.get("/v1/devices", headers=self.auth).json()["devices"]], ["dev-b"])

    def test_discover_capabilities_settings_and_checks(self):
        device_id = self.pair("codie-a.test")
        found = self.http.post("/v1/discover", headers=self.auth).json()["devices"]
        self.assertEqual({d["paired_device_id"] for d in found}, {"dev-a", None})
        report = self.http.get(f"/v1/devices/{device_id}/capabilities", headers=self.auth).json()
        self.assertTrue(report["capabilities"])
        self.assertEqual(self.http.put("/v1/settings", json={"mode": "provider"}, headers=self.auth).json()["mode"], "provider")
        self.assertEqual(self.http.put("/v1/settings", json={"mode": "dream"}, headers=self.auth).status_code, 400)
        self.assertEqual(self.http.put("/v1/settings", json={"mode": "body"}, headers=self.auth).json()["mode"], "body")
        self.assertEqual(self.http.post(f"/v1/devices/{device_id}/checks/tone", headers=self.auth).json()["state"], "completed")
        self.assertEqual(self.http.post(f"/v1/devices/{device_id}/checks/animate", headers=self.auth).json()["state"], "completed")

    def test_confirmations_fill_in_the_capability_report_and_unpair_clears_them(self):
        device_id = self.pair("codie-a.test")
        caps = lambda: {c["id"]: c for c in self.http.get(f"/v1/devices/{device_id}/capabilities", headers=self.auth).json()["capabilities"]}
        self.assertEqual(caps()["character.outfit"]["status"], "documented_untested")
        check = self.http.post(f"/v1/devices/{device_id}/checks/outfit", headers=self.auth).json()
        self.assertEqual((check["state"], check["confirms"]), ("completed", ["character.outfit"]))
        r = self.http.post(f"/v1/devices/{device_id}/confirmations", json={"capabilities": check["confirms"], "works": True}, headers=self.auth)
        self.assertEqual(r.status_code, 200)
        after = caps()["character.outfit"]
        self.assertEqual((after["status"], after["confirmed_here"]), ("verified", True))
        self.http.post(f"/v1/devices/{device_id}/confirmations", json={"capabilities": ["screen.power"], "works": False}, headers=self.auth)
        self.assertEqual((caps()["screen.power"]["status"], caps()["screen.power"]["confirmed_here"]), ("documented_untested", False))
        self.assertEqual(self.http.post(f"/v1/devices/{device_id}/confirmations", json={"capabilities": "x"}, headers=self.auth).status_code, 400)
        self.http.delete(f"/v1/devices/{device_id}", headers=self.auth)
        self.assertEqual(self.rig.settings.confirmations(device_id), {})

    def test_new_checks(self):
        device_id = self.pair("codie-a.test")
        fake = self.rig.by_id["dev-a"]
        screen = self.http.post(f"/v1/devices/{device_id}/checks/screen", headers=self.auth).json()
        self.assertEqual(screen["state"], "completed")
        self.assertTrue(fake.screen_on)  # turned back on
        animate = self.http.post(f"/v1/devices/{device_id}/checks/animate", headers=self.auth).json()
        self.assertEqual(animate["data"]["context"], "dance_groove")  # distinctive beats plain "talk"
        expression = self.http.post(f"/v1/devices/{device_id}/checks/expression", headers=self.auth).json()
        self.assertEqual((expression["state"], expression["data"]["channel"]), ("completed", "happy"))
        self.assertEqual(fake.expression_owner, "")

    def test_setup_finished_is_kept_by_the_service_and_cleared_on_unpair(self):
        device_id = self.pair("codie-a.test")
        listed = lambda: {d["device_id"]: d for d in self.http.get("/v1/devices", headers=self.auth).json()["devices"]}
        self.assertFalse(listed()[device_id]["setup_finished"])
        r = self.http.put(f"/v1/devices/{device_id}/setup", json={"finished": True}, headers=self.auth)
        self.assertEqual(r.json(), {"device_id": device_id, "setup_finished": True})
        self.assertTrue(listed()[device_id]["setup_finished"])
        self.assertEqual(self.http.put(f"/v1/devices/{device_id}/setup", json={"finished": "yes"}, headers=self.auth).status_code, 400)
        self.http.put(f"/v1/devices/{device_id}/setup", json={"finished": False}, headers=self.auth)  # "Run setup again"
        self.assertFalse(listed()[device_id]["setup_finished"])
        self.http.put(f"/v1/devices/{device_id}/setup", json={"finished": True}, headers=self.auth)
        self.http.delete(f"/v1/devices/{device_id}", headers=self.auth)
        self.assertFalse(self.rig.settings.setup_finished(device_id))
        self.assertEqual(self.http.put("/v1/devices/nope/setup", json={"finished": True}, headers=self.auth).status_code, 404)

    def test_online_follows_the_device(self):
        device_id = self.pair("codie-a.test")
        online = lambda: self.http.get(f"/v1/devices/{device_id}/online", headers=self.auth).json()["online"]
        self.assertTrue(online())
        self.rig.by_id["dev-a"].offline = True
        self.assertFalse(online())
        self.rig.by_id["dev-a"].offline = False
        self.assertTrue(online())

    def test_silent_checks_only_read(self):
        device_id = self.pair("codie-a.test")
        fake = self.rig.by_id["dev-a"]
        before = len([m for m, _ in fake.requests if m != "GET"])
        brightness = self.http.post(f"/v1/devices/{device_id}/checks/brightness", headers=self.auth).json()
        self.assertEqual(brightness["state"], "completed")
        self.assertEqual(brightness["data"]["level"], fake.brightness["level"])
        library = self.http.post(f"/v1/devices/{device_id}/checks/library", headers=self.auth).json()
        self.assertEqual(library["state"], "completed")
        self.assertGreater(library["data"]["entries"], 0)
        self.assertEqual(len([m for m, _ in fake.requests if m != "GET"]), before)  # nothing written

    def test_feature_tests_restore_what_they_change(self):
        device_id = self.pair("codie-a.test")
        fake = self.rig.by_id["dev-a"]
        run = lambda name, params=None: self.http.post(f"/v1/devices/{device_id}/checks/{name}",
                                                      json={"params": params} if params else None, headers=self.auth).json()
        lights, brightness, cloth = dict(fake.lights), dict(fake.brightness), fake.model_state()["cloth_number"]
        for name in ("lights", "dim", "image", "outfit", "light_pattern", "preference"):
            r = run(name)
            self.assertEqual(r["state"], "completed", (name, r))
        self.assertEqual(fake.lights, lights)
        self.assertEqual(fake.brightness, brightness)
        self.assertEqual(fake.model_state()["cloth_number"], cloth)
        self.assertIsNone(fake.light_preview)
        self.assertEqual(run("light_pattern", {"project": "project_sim_1"})["state"], "completed")
        self.assertEqual(run("light_pattern", {"project": "nope"})["state"], "failed")

    def test_light_switch_blink_sends_every_switch(self):
        device_id = self.pair("codie-a.test")
        fake = self.rig.by_id["dev-a"]
        sent = []
        original = fake._set_lights
        fake.routes[("POST", "/data/user/light-master-switch")] =lambda rq: (sent.append(dict(rq.json)), original(rq))[1]
        self.http.post(f"/v1/devices/{device_id}/checks/lights", headers=self.auth)
        self.assertEqual(sent[0], {"enabled": False, "normalEnabled": False, "musicEnabled": False})
        self.assertEqual(sent[-1], {"enabled": True, "normalEnabled": True, "musicEnabled": True})

    def test_picker_checks_take_params_and_options(self):
        device_id = self.pair("codie-a.test")
        options = lambda name, q="": self.http.get(f"/v1/devices/{device_id}/checks/{name}/options{q}", headers=self.auth).json()
        run = lambda name, params: self.http.post(f"/v1/devices/{device_id}/checks/{name}", json={"params": params}, headers=self.auth).json()
        slots = options("character")
        self.assertEqual(run("character", {"slot": slots["default"]})["data"]["slot"], slots["default"])  # one-way
        self.assertEqual(self.rig.by_id["dev-a"].slot, slots["default"])
        contexts = options("animate")
        found = options("animate", f"?context={contexts['default']}")
        r = run("animate", {"animation_id": found["default"], "context": contexts["default"]})
        self.assertEqual((r["state"], str(r["data"]["animation_id"])), ("completed", found["default"]))
        channel = options("expression")["default"]
        self.assertEqual(run("expression", {"channel": channel})["data"]["channel"], channel)
        self.assertEqual(run("expression", {"channel": "not-a-channel"})["state"], "failed")
        self.assertEqual(self.http.get(f"/v1/devices/{device_id}/checks/nope/options", headers=self.auth).status_code, 400)
        self.assertEqual(self.http.post(f"/v1/devices/{device_id}/checks/tone", json={"params": "x"}, headers=self.auth).status_code, 400)

    def test_self_verifying_checks_record_their_answer(self):
        device_id = self.pair("codie-a.test")
        r = self.http.post(f"/v1/devices/{device_id}/checks/proactive", headers=self.auth).json()
        self.assertEqual((r["state"], r["auto"]), ("completed", True))
        self.assertTrue(self.rig.settings.confirmations(device_id)["system.proactive_control"]["works"])
        tone = self.http.post(f"/v1/devices/{device_id}/checks/tone", headers=self.auth).json()
        self.assertFalse(tone["auto"])
        self.assertNotIn("voice.playback", self.rig.settings.confirmations(device_id))  # the user answers that one

    def test_activity_log_records_filters_and_survives_a_restart(self):
        device_id = self.pair("codie-a.test")
        get = lambda q="": self.http.get(f"/v1/log{q}", headers=self.auth).json()["entries"]
        self.assertEqual(get()[0]["topic"], "device.paired")
        self.http.post(f"/v1/devices/{device_id}/checks/expression", json={"params": {"channel": "nope"}}, headers=self.auth)
        self.http.post(f"/v1/devices/{device_id}/checks/tone", headers=self.auth)
        problems = get("?level=problem")
        self.assertEqual([e["message"] for e in problems], ["Test 'expression' failed: Expression channel 'nope' isn't bound on this character"])
        newest = get()[0]["id"]
        self.assertEqual(get(f"?since={newest}"), [])
        self.assertEqual(self.http.get("/v1/log?level=loud", headers=self.auth).status_code, 400)
        # CODIE going offline and back is logged once each way.
        self.rig.by_id["dev-a"].offline = True
        self.http.get(f"/v1/devices/{device_id}/online", headers=self.auth)
        self.http.get(f"/v1/devices/{device_id}/online", headers=self.auth)
        self.rig.by_id["dev-a"].offline = False
        self.http.get(f"/v1/devices/{device_id}/online", headers=self.auth)
        self.assertEqual([e["topic"] for e in get()[:2]], ["device.online", "device.offline"])
        # A new service (a restart) reads the same log.
        again = TestClient(create_app(self.rig.service()))
        self.assertEqual(again.get("/v1/log", headers=self.auth).json()["entries"][0]["id"], get()[0]["id"])

    def test_activity_log_captures_codie_errors_once_and_never_keys(self):
        device_id = self.pair("codie-a.test")
        svc = self.app.state.service
        fake = self.rig.by_id["dev-a"]
        sid = self.http.post("/v1/services", json={"provider_id": "openai", "name": "OpenAI", "api_key": "sk-secret-123"},
                             headers=self.auth).json()["id"]
        r = self.http.post(f"/v1/devices/{device_id}/routing", json={"routes": {"llm": {"target": "service", "service_id": sid, "model": "m"}}},
                           headers=self.auth)
        self.assertEqual(r.status_code, 200, r.text)
        pid = svc.services.profiles_for(svc.device(device_id).provider.device_key)[sid]
        fake.ai_last_error = {"profile_id": pid, "code": "AUTH_ERROR", "message": "bad key", "occurred_at_ms": 111}
        first = self.http.portal.call(svc.watcher.check_errors, device_id)
        self.assertEqual(first["code"], "AUTH_ERROR")
        self.assertIsNone(self.http.portal.call(svc.watcher.check_errors, device_id))  # same record: not again
        entry = self.http.get("/v1/log?level=problem", headers=self.auth).json()["entries"][0]
        self.assertIn("AUTH_ERROR", entry["message"])
        self.assertNotIn("sk-secret-123", svc.activity.path.read_text(encoding="utf-8"))

    def test_last_tested_is_kept_per_device(self):
        device_id = self.pair("codie-a.test")
        self.http.post(f"/v1/devices/{device_id}/checks/tone", headers=self.auth)
        self.http.post(f"/v1/devices/{device_id}/checks/expression", json={"params": {"channel": "nope"}}, headers=self.auth)
        runs = self.http.get(f"/v1/devices/{device_id}/checks", headers=self.auth).json()["runs"]
        self.assertEqual((runs["tone"]["state"], runs["expression"]["state"]), ("completed", "failed"))
        self.assertGreater(runs["tone"]["at"], 0)
        self.http.delete(f"/v1/devices/{device_id}", headers=self.auth)
        self.assertEqual(self.rig.settings.runs(device_id), {})

    def test_log_interval_setting(self):
        self.assertEqual(self.http.get("/v1/service", headers=self.auth).json()["log_interval_s"], 30)
        self.assertEqual(self.http.put("/v1/settings", json={"log_interval_s": 5}, headers=self.auth).json()["log_interval_s"], 5)
        for bad in (0, 1.5, "5", True):
            self.assertEqual(self.http.put("/v1/settings", json={"log_interval_s": bad}, headers=self.auth).status_code, 400, bad)
        self.assertEqual(self.rig.settings.log_interval_s, 5)

    def test_images_get_a_layout(self):
        device_id = self.pair("codie-a.test")
        img = base64.b64encode(b"\x89PNG fake").decode()
        r = self.cmd(device_id, "screen.image", {"image_base64": img, "seconds": 1})
        self.assertNotEqual(r["state"], "failed", r)  # the simulator, like CODIE, refuses images without a layout
        layout = {"x_percent": 10, "y_percent": 10, "width_percent": 50, "height_percent": 50, "fit": "cover"}
        self.assertNotEqual(self.cmd(device_id, "screen.image", {"image_base64": img, "layout": layout})["state"], "failed")

    def test_latest_provider_error(self):
        device_id = self.pair("codie-a.test")
        fake = self.rig.by_id["dev-a"]
        fake.ai_last_error = {}
        self.assertIsNone(self.http.get(f"/v1/devices/{device_id}/provider/latest-error", headers=self.auth).json()["error"])
        fake.ai_last_error = {"profile_id": "p1", "code": "NETWORK_ERROR", "message": "i/o timeout", "occurred_at_ms": 1}
        err = self.http.get(f"/v1/devices/{device_id}/provider/latest-error", headers=self.auth).json()["error"]
        self.assertEqual((err["code"], err["message"]), ("NETWORK_ERROR", "i/o timeout"))

    def test_wrong_pairing_code_is_an_error(self):
        r = self.http.post("/v1/pairing", json={"host": "codie-a.test", "port": 8081}, headers=self.auth)
        pid = r.json()["pairing_id"]
        wrong = "000000" if self.rig.devices["codie-a.test"].displayed_code != "000000" else "111111"
        r = self.http.post(f"/v1/pairing/{pid}/confirm", json={"code": wrong}, headers=self.auth)
        self.assertEqual(r.status_code, 401)
        self.assertEqual(self.http.delete(f"/v1/pairing/{pid}", headers=self.auth).json()["cancelled"], True)


class EventsTests(ServiceCase):
    def test_event_stream_carries_device_state_and_command_results(self):
        device_id = self.pair("codie-a.test")
        with self.http.websocket_connect(f"/v1/events?token={self.rig.settings.token}&device_id={device_id}"
                                         f"&topics=character_model") as ws:
            seen = [json.loads(ws.receive_text())["topic"] for _ in range(2)]
            self.assertEqual(seen, ["connection.ready", "character_model"])
            self.cmd(device_id, "device.state", cid="evt-1")
            event = json.loads(ws.receive_text())
            self.assertEqual((event["topic"], event["correlation_id"]), ("command.result", "evt-1"))

    def test_event_stream_requires_the_token(self):
        with self.assertRaises(Exception):
            with self.http.websocket_connect("/v1/events?token=wrong") as ws:
                ws.receive_text()


class LauncherTests(ServiceCase):
    def test_shutdown_endpoint_stops_the_service(self):
        stopped = []
        svc = self.app.state.service
        self.assertEqual(self.http.post("/v1/shutdown", headers=self.auth).status_code, 404)  # not under serve()
        svc.stop = lambda: stopped.append(True)
        self.assertTrue(self.http.post("/v1/shutdown", headers=self.auth).json()["stopping"])
        self.assertEqual(self.http.post("/v1/shutdown").status_code, 401)  # token required
        import time
        time.sleep(0.5)
        self.assertEqual(stopped, [True])

    def test_icon_is_a_valid_png_and_ico(self):
        import struct
        from open27.shortcut import icon_ico, icon_png
        png = icon_png(64)
        self.assertTrue(png.startswith(b"\x89PNG\r\n\x1a\n"))
        self.assertEqual(struct.unpack(">II", png[16:24]), (64, 64))
        ico = icon_ico(png)
        self.assertEqual(struct.unpack("<HHH", ico[:6]), (0, 1, 1))
        self.assertEqual(ico[22:], png)

    def test_launcher_sees_no_service_on_a_free_port(self):
        from open27 import launcher
        self.assertIsNone(launcher.health(9))
        self.assertFalse(launcher._port_busy(9))


class RestartTests(ServiceCase):
    def test_health_reports_build_and_update_ready(self):
        h = self.http.get("/v1/health").json()
        self.assertTrue(h["build"])
        self.assertEqual(h["build"], h["build_on_disk"])
        self.assertFalse(h["update_ready"])
        self.assertEqual(h["pid"], os.getpid())
        self.app.state.service.build = "older000000"  # as if the code on disk changed after start
        self.assertTrue(self.http.get("/v1/health").json()["update_ready"])
        info = self.http.get("/v1/service", headers=self.auth).json()
        self.assertTrue(info["update_ready"])
        self.assertFalse(info["can_restart"])

    def test_restart_endpoint_needs_serve_and_the_token(self):
        import time
        svc = self.app.state.service
        self.assertEqual(self.http.post("/v1/restart", headers=self.auth).status_code, 404)  # not under serve()
        calls = []
        svc.restart = lambda: calls.append(True)
        self.assertEqual(self.http.post("/v1/restart").status_code, 401)
        r = self.http.post("/v1/restart", headers=self.auth).json()
        self.assertTrue(r["restarting"])
        self.assertEqual(r["pid"], os.getpid())
        time.sleep(0.5)
        self.assertEqual(calls, [True])

    def test_fingerprint_changes_with_the_code_on_disk(self):
        from open27.launcher import build_fingerprint
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "a.py").write_text("x = 1\n")
            (root / "notes.txt").write_text("ignored")
            first = build_fingerprint(root)
            self.assertEqual(first, build_fingerprint(root))
            (root / "notes.txt").write_text("still ignored, longer")
            self.assertEqual(first, build_fingerprint(root))
            (root / "a.py").write_text("x = 22\n")
            self.assertNotEqual(first, build_fingerprint(root))

    def test_serve_relaunches_after_restart_with_the_same_options(self):
        import socket
        import threading
        import time
        import urllib.request
        from open27 import launcher
        from open27.host.server import serve
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        svc = self.rig.service()
        svc.lan, svc.port = True, port
        spawned = []
        original = launcher.spawn_service
        launcher.spawn_service = lambda p, lan=False: spawned.append((p, lan))
        try:
            thread = threading.Thread(target=serve, kwargs={"port": port, "service": svc, "relaunch": True}, daemon=True)
            thread.start()
            for _ in range(100):
                if launcher.health(port):
                    break
                time.sleep(0.05)
            req = urllib.request.Request(f"http://127.0.0.1:{port}/v1/restart", method="POST", data=b"",
                                         headers={"Authorization": f"Bearer {self.rig.settings.token}"})
            with urllib.request.urlopen(req, timeout=5) as r:
                self.assertTrue(json.loads(r.read())["restarting"])
            thread.join(10)
            self.assertFalse(thread.is_alive())
        finally:
            launcher.spawn_service = original
        self.assertEqual(spawned, [(port, True)])
        self.assertIsNone(launcher.health(port))

    def test_a_custom_service_does_not_offer_restart_by_default(self):
        self.assertIsNone(self.app.state.service.restart)


class RestartHelperTests(unittest.TestCase):
    """restart_service/stop_service and the launcher's stale-service check, with the network faked."""

    def setUp(self):
        from open27 import launcher
        self.l = launcher
        self.saved = {n: getattr(launcher, n) for n in ("health", "service_request", "spawn_service", "_port_busy", "_wait", "_token")}
        self.calls = []
        launcher._token = lambda: "o27_test"
        launcher._wait = lambda cond, timeout, step=0.25: cond()
        launcher.spawn_service = lambda port, lan=False: self.calls.append(("spawn", port, lan))

    def tearDown(self):
        for n, f in self.saved.items():
            setattr(self.l, n, f)

    def test_restart_waits_for_a_new_process(self):
        seq = iter([{"ok": True, "pid": 1}, {"ok": True, "pid": 2}])
        self.l.health = lambda port, timeout=1.5: next(seq)

        def request(port, method, path, timeout=5.0):
            self.calls.append((method, path))
            return 200, {"pid": 1}
        self.l.service_request = request
        self.assertTrue(self.l.restart_service(2727))
        self.assertEqual(self.calls, [("POST", "/v1/restart")])

    def test_older_service_is_stopped_then_started(self):
        state = {"up": True}
        self.l.health = lambda port, timeout=1.5: {"ok": True, "pid": 1} if state["up"] else None
        self.l._port_busy = lambda port: state["up"]

        def request(port, method, path, timeout=5.0):
            self.calls.append((method, path))
            if path == "/v1/restart":
                return 405, {}
            state["up"] = False
            return 200, {"stopping": True}
        self.l.service_request = request

        def spawn(port, lan=False):
            self.calls.append(("spawn", port, lan))
            state["up"] = True
        self.l.spawn_service = spawn
        self.assertTrue(self.l.restart_service(2727))
        self.assertEqual(self.calls, [("POST", "/v1/restart"), ("POST", "/v1/shutdown"), ("spawn", 2727, False)])

    def test_restart_starts_it_when_nothing_is_running(self):
        state = {"up": False}
        self.l.health = lambda port, timeout=1.5: {"ok": True, "pid": 9} if state["up"] else None
        self.l._port_busy = lambda port: False

        def spawn(port, lan=False):
            self.calls.append(("spawn", port, lan))
            state["up"] = True
        self.l.spawn_service = spawn
        self.assertTrue(self.l.restart_service(2727, lan=True))
        self.assertEqual(self.calls, [("spawn", 2727, True)])

    def test_launcher_restarts_only_a_stale_service(self):
        import webbrowser
        opened, restarted = [], []
        saved_open, saved_restart = webbrowser.open, self.l.restart_service
        webbrowser.open = lambda url: opened.append(url)
        self.l.restart_service = lambda port, **kw: restarted.append(port) or True
        try:
            build = self.l.build_fingerprint()
            self.l.health = lambda port, timeout=1.5: {"ok": True, "build": build, "pid": 1}
            self.assertEqual(self.l.main(["--port", "2799"]), 0)
            self.assertEqual(restarted, [])
            self.l.health = lambda port, timeout=1.5: {"ok": True, "pid": 1}  # from before builds were reported
            self.assertEqual(self.l.main(["--port", "2799"]), 0)
            self.assertEqual(restarted, [2799])
            self.assertEqual(opened, ["http://127.0.0.1:2799/"] * 2)
        finally:
            webbrowser.open, self.l.restart_service = saved_open, saved_restart

    def test_service_command_is_windowless_and_keeps_options(self):
        cmd = self.l.service_command(2799, lan=True)
        self.assertEqual(cmd[1:], ["-m", "open27.launcher", "--port", "2799", "--no-browser", "--lan"])
        self.assertNotIn("--lan", self.l.service_command(2799))


class CliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old = os.environ.get("OPEN27_CONFIG_DIR")
        os.environ["OPEN27_CONFIG_DIR"] = self.tmp.name

    def tearDown(self):
        if self.old is None:
            os.environ.pop("OPEN27_CONFIG_DIR", None)
        else:
            os.environ["OPEN27_CONFIG_DIR"] = self.old
        self.tmp.cleanup()

    def test_stop_and_restart_commands(self):
        from open27 import launcher
        self.assertEqual(cli.main(["stop", "--port", "9"]), 0)  # nothing running: says so, succeeds
        saved = launcher.restart_service
        try:
            launcher.restart_service = lambda port, **kw: False
            self.assertEqual(cli.main(["restart", "--port", "9"]), 1)
            launcher.restart_service = lambda port, **kw: True
            self.assertEqual(cli.main(["restart", "--port", "9"]), 0)
        finally:
            launcher.restart_service = saved

    def test_exit_codes(self):
        self.assertEqual(cli.main(["mode"]), 0)
        self.assertEqual(cli.main(["mode", "body"]), 0)
        self.assertEqual(cli.main(["mode", "provider"]), 0)
        self.assertEqual(cli.main(["mode", "body"]), 0)
        self.assertEqual(cli.main(["provider", "status"]), 1)  # nothing paired
        self.assertEqual(cli.main(["token"]), 0)
        self.assertEqual(cli.main(["devices"]), 1)          # nothing paired
        self.assertEqual(cli.main(["status"]), 1)           # nothing paired
        self.assertEqual(cli.main(["unpair", "nope"]), 1)
        self.assertEqual(cli.main(["pair", "127.0.0.1", "--port", "9", "--code", "123456"]), 1)  # nothing listening
        with self.assertRaises(SystemExit) as ctx:
            cli.main(["test", "--check", "bogus"])
        self.assertEqual(ctx.exception.code, 2)

    def test_pair_status_and_unpair_against_the_simulator(self):
        fake = FakeDevice()
        original = cli.DeviceClient

        class SimClient(DeviceClient):
            def __init__(self, host, port=8081, **kw):
                super().__init__(host, port, transport=fake.transport(), **{k: v for k, v in kw.items() if k != "transport"})

            @classmethod
            def from_credentials(cls, creds, **kw):
                return cls(creds.host, creds.port, credentials=creds, **kw)

        cli.DeviceClient = SimClient
        try:
            # The code only exists after the pairing request, so read it when asked.
            import builtins
            real_input = builtins.input
            builtins.input = lambda prompt="": fake.displayed_code
            try:
                self.assertEqual(cli.main(["pair", "codie.test"]), 0)
            finally:
                builtins.input = real_input
            self.assertEqual(cli.main(["devices"]), 0)
            self.assertEqual(cli.main(["unpair", fake.device_id]), 0)
            self.assertEqual(cli.main(["devices"]), 1)
        finally:
            cli.DeviceClient = original


class AppPairingTests(unittest.TestCase):
    """Pairing with the host's own app (CR14 c6): Open27 asks, the app approves and issues the key."""

    APP = "http://127.0.0.1:8000"

    def start_with(self, **app_options):
        from open27.sim.fake_device import FakePairingApp
        self.fake_app = FakePairingApp(**app_options)
        self.rig = Rig()
        svc = self.rig.service()
        svc.app_pairings.client.transport = self.fake_app.transport
        svc.app_pairings.min_poll_s = 0
        self.svc = svc
        self.http = TestClient(create_app(svc))
        self.http.__enter__()
        self.auth = {"Authorization": f"Bearer {self.rig.settings.token}"}
        r = self.http.post("/v1/pairing", json={"host": "codie-a.test", "port": 8081}, headers=self.auth)
        code = self.rig.devices["codie-a.test"].displayed_code
        r = self.http.post(f"/v1/pairing/{r.json()['pairing_id']}/confirm", json={"code": code}, headers=self.auth)
        self.device_id = r.json()["device"]["device_id"]

    def tearDown(self):
        if hasattr(self, "http"):
            self.http.__exit__(None, None, None)
            self.rig.close()

    def pair(self, address=APP):
        return self.http.post("/v1/app-pairing", json={"address": address, "device_id": self.device_id}, headers=self.auth)

    def wait(self, pairing_id):
        import time
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            status = self.http.get(f"/v1/app-pairing/{pairing_id}", headers=self.auth).json()
            if status["state"] != "pending":
                return status
            time.sleep(0.02)
        self.fail("pairing stayed pending")

    def services(self):
        return self.http.get("/v1/services", headers=self.auth).json()["services"]

    def test_happy_path_saves_a_relayed_app_service_with_the_issued_key(self):
        self.start_with()
        check = self.http.post("/v1/app-pairing/check", json={"address": self.APP}, headers=self.auth).json()
        self.assertEqual(check, {"supported": True, "app_name": "Fixture App", "replaces": None, "replaces_name": None})
        r = self.pair()
        self.assertEqual(r.status_code, 201, r.text)
        started = r.json()
        self.assertRegex(started["code"], r"^\d{6}$")
        sent = self.fake_app.received[0]
        self.assertEqual((sent["device_id"], sent["code"]), (self.device_id, started["code"]))
        self.assertGreaterEqual(len(sent["verifier"]), 32)
        status = self.wait(started["pairing_id"])
        self.assertEqual(status["state"], "saved", status)
        self.assertNotIn("code", status)
        [service] = self.services()
        self.assertEqual(service["id"], status["service_id"])
        self.assertEqual((service["name"], service["base_url"], service["is_app"], service["relay"], service["has_key"]),
                         ("Fixture App", "http://127.0.0.1:8000/relay/v1", True, True, True))
        self.assertEqual(self.svc.services.key(service["id"]), self.fake_app.issued[0])
        self.assertEqual(self.fake_app.collects, 1)  # collected once

    def test_the_key_and_verifier_never_reach_the_page_or_the_log(self):
        self.start_with()
        started = self.pair().json()
        self.wait(started["pairing_id"])
        key, verifier = self.fake_app.issued[0], self.fake_app.received[0]["verifier"]
        seen = json.dumps(started) + json.dumps(self.http.get(f"/v1/app-pairing/{started['pairing_id']}", headers=self.auth).json()) \
            + json.dumps(self.services()) + json.dumps(self.http.get("/v1/log", headers=self.auth).json())
        seen += Path(self.svc.activity.path).read_text(encoding="utf-8")
        self.assertNotIn(key, seen)
        self.assertNotIn(verifier, seen)
        messages = [e["message"] for e in self.http.get("/v1/log", headers=self.auth).json()["entries"]]
        self.assertIn("Paired with Fixture App: service saved", messages)

    def test_collect_is_single_use(self):
        self.start_with()
        started = self.pair().json()
        self.wait(started["pairing_id"])
        [request_id] = self.fake_app.requests
        again = self.fake_app.handle(__import__("httpx").Request(
            "POST", f"{self.APP}/pair/v1/requests/{request_id}/collect",
            json={"verifier": self.fake_app.received[0]["verifier"]}))
        self.assertEqual(again.status_code, 410)

    def test_denied_and_expired_say_so(self):
        self.start_with(answer="deny")
        status = self.wait(self.pair().json()["pairing_id"])
        self.assertEqual((status["state"], status["reason"]), ("denied", "The user said no"))
        self.assertEqual(self.services(), [])
        self.tearDown()
        self.start_with(answer="expire")
        self.assertEqual(self.wait(self.pair().json()["pairing_id"])["state"], "expired")
        self.tearDown()
        self.start_with(answer=None, expires_in_s=0.2)
        status = self.wait(self.pair().json()["pairing_id"])
        self.assertEqual(status["state"], "expired")
        self.assertEqual(len(self.fake_app.cancelled), 1)  # Open27 told the app to drop it
        self.assertEqual(self.services(), [])

    def test_cancel_drops_the_request_at_the_app(self):
        self.start_with(answer=None)
        started = self.pair().json()
        r = self.http.delete(f"/v1/app-pairing/{started['pairing_id']}", headers=self.auth)
        self.assertEqual(r.json()["state"], "cancelled")
        self.assertEqual(len(self.fake_app.cancelled), 1)

    def test_only_apps_on_this_computer(self):
        self.start_with()
        for address in ("http://192.168.1.20:8000", "http://example.com", "ftp://127.0.0.1:21"):
            r = self.pair(address)
            self.assertEqual(r.status_code, 400, address)
            self.assertIn("on this computer", r.json()["error"]["message"])
        self.assertEqual(self.fake_app.received, [])
        self.assertEqual(self.pair("http://localhost:8000").status_code, 201)

    def test_wrong_shapes_and_redirects_are_refused_before_anything_is_sent(self):
        for shape in ("discovery", "version", "redirect"):
            self.start_with(shape=shape)
            r = self.pair()
            self.assertIn(r.status_code, (400, 404), (shape, r.text))
            self.assertEqual(self.fake_app.received, [], shape)
            check = self.http.post("/v1/app-pairing/check", json={"address": self.APP}, headers=self.auth).json()
            self.assertFalse(check["supported"], shape)
            self.tearDown()
        self.start_with(has_pairing=False)
        self.assertIn("doesn't offer pairing", self.pair().json()["error"]["message"])

    def test_an_address_off_this_computer_in_the_collect_is_not_saved(self):
        self.start_with(shape="base_url")
        status = self.wait(self.pair().json()["pairing_id"])
        self.assertEqual(status["state"], "failed")
        self.assertEqual(self.services(), [])

    def test_pairing_again_replaces_the_service_at_the_same_address(self):
        self.start_with()
        manual = self.http.post("/v1/services", json={"provider_id": "custom_openai_compatible", "name": "My app",
                                                      "base_url": "http://localhost:8000/old/v1", "api_key": "old-key",
                                                      "is_app": True, "relay": True}, headers=self.auth).json()
        check = self.http.post("/v1/app-pairing/check", json={"address": self.APP}, headers=self.auth).json()
        self.assertEqual((check["replaces"], check["replaces_name"]), (manual["id"], "My app"))
        status = self.wait(self.pair().json()["pairing_id"])
        self.assertEqual((status["state"], status["service_id"], status["replaces"]), ("saved", manual["id"], manual["id"]))
        [service] = self.services()
        self.assertEqual(service["base_url"], "http://127.0.0.1:8000/relay/v1")
        self.assertEqual(self.svc.services.key(manual["id"]), self.fake_app.issued[0])

    def test_app_refusals_carry_the_apps_reason(self):
        self.start_with(answer=None)
        self.pair()
        r = self.pair()  # the app holds one pending request at a time
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.json()["error"]["message"], "Another pairing request is waiting for approval")

    def test_device_must_be_paired(self):
        self.start_with()
        r = self.http.post("/v1/app-pairing", json={"address": self.APP, "device_id": "nope"}, headers=self.auth)
        self.assertEqual(r.status_code, 400)


if __name__ == "__main__":
    unittest.main()
