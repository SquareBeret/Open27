# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
#
# Copyright (c) 2026 Square Beret

"""Watching the services CODIE depends on, automatic fallback (off by default) and the app lease."""

from __future__ import annotations

import http.server
import threading
import time

import httpx

from open27.host.api import HostLease
from test_host import ServiceCase


class _Models(http.server.BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        body = b'{"data": [{"id": "sim-model"}]}'
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class WatchTests(ServiceCase):
    def setUp(self):
        super().setUp()
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Models)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.svc = self.app.state.service
        self.events = []
        publish = self.svc.publish
        self.svc.publish = lambda e: (self.events.append(e), publish(e))
        self.device_id = self.pair("codie-a.test")
        self.fake = self.rig.by_id[self.device_id]
        sid = self.http.post("/v1/services", json={"provider_id": "custom_openai_compatible", "name": "Model box",
                                                   "base_url": f"http://127.0.0.1:{self.port}/v1"}, headers=self.auth).json()["id"]
        r = self.http.post(f"/v1/devices/{self.device_id}/routing", json={"routes": {
            "llm": {"target": "service", "service_id": sid, "model": "sim-model"}}}, headers=self.auth)
        self.assertEqual(r.status_code, 200, r.text)

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        super().tearDown()

    def check(self):
        return self.http.get(f"/v1/devices/{self.device_id}/health", headers=self.auth).json()

    def stop_server(self):
        self.server.shutdown()
        self.server.server_close()

    def llm_target(self):
        status = self.http.get(f"/v1/devices/{self.device_id}/routing", headers=self.auth).json()
        return next(r["target"] for r in status["routes"] if r["capability"] == "llm")

    def test_ok_then_one_miss_is_a_blip_then_unreachable(self):
        self.assertEqual(self.check()["health"]["llm"]["state"], "ok")
        self.assertNotIn("vlm", self.check()["health"])  # jobs on CODE27's cloud aren't watched
        self.stop_server()
        self.assertEqual(self.check()["health"]["llm"]["state"], "ok")
        h = self.check()["health"]["llm"]
        self.assertEqual(h["state"], "unreachable")
        self.assertIn("Model box", h["detail"])
        topics = [(e["topic"], e["data"].get("state")) for e in self.events if e["topic"] == "route.health"]
        self.assertEqual(topics, [("route.health", "ok"), ("route.health", "unreachable")])
        status = self.http.get(f"/v1/devices/{self.device_id}/routing", headers=self.auth).json()
        self.assertEqual(status["health"]["llm"]["state"], "unreachable")

    def test_codie_switching_to_her_cloud_backend_is_noticed_logged_and_fixable(self):
        for profile in self.fake.ai_profiles.values():
            profile["credential_status"] = "valid"  # CODIE's own connection test passed (her view of 127.0.0.1 can't)
        self.check()
        self.assertEqual(self.fake.ai_backend, "local_harness")
        self.fake.ai_backend = "cloud"  # as CODIE or her Lab page might do
        status = self.http.get(f"/v1/devices/{self.device_id}/routing", headers=self.auth).json()
        self.assertTrue(status["services_ignored"])
        self.check(), self.check()
        drift = [e["data"] for e in self.events if e["topic"] == "provider.backend"]
        self.assertEqual(drift, [{"backend": "cloud", "services_ignored": True, "jobs": ["llm"], "reason": "cloud_backend"}],
                         "logged once, not every check")
        log = self.http.get(f"/v1/log?device_id={self.device_id}", headers=self.auth).json()
        self.assertTrue(any("cloud backend" in e["message"] for e in log["entries"]))
        # the page's one-click fix: apply with no route changes settles the backend again
        fixed = self.http.post(f"/v1/devices/{self.device_id}/routing", json={"routes": {}}, headers=self.auth).json()
        self.assertFalse(fixed["services_ignored"])
        self.assertEqual(self.fake.ai_backend, "local_harness")
        self.check()
        self.assertFalse([e for e in self.events if e["topic"] == "provider.backend"][-1]["data"]["services_ignored"])

    def test_no_move_to_the_cloud_unless_turned_on(self):
        self.stop_server()
        self.check(), self.check(), self.check()
        self.assertEqual(self.llm_target(), "provider")  # off by default: nothing moves upstream
        self.assertFalse(self.http.get("/v1/service", headers=self.auth).json()["auto_fallback"])
        self.assertEqual(self.http.put("/v1/settings", json={"auto_fallback": "yes"}, headers=self.auth).status_code, 400)
        self.http.put("/v1/settings", json={"auto_fallback": True}, headers=self.auth)
        body = self.check()
        self.assertEqual(self.llm_target(), "company_cloud")
        self.assertEqual(body["fallbacks"][0]["job"], "llm")
        self.assertNotIn("llm", body["health"])
        self.assertTrue(any(e["data"].get("fell_back") for e in self.events if e["topic"] == "route.health"))

    def test_memory_falls_back_to_same_as_language_not_the_cloud(self):
        sid = self.http.post("/v1/services", json={"provider_id": "custom_openai_compatible", "name": "Memory box",
                                                   "base_url": "http://127.0.0.1:9/v1"}, headers=self.auth).json()["id"]
        r = self.http.post(f"/v1/devices/{self.device_id}/routing", json={"routes": {
            "memory": {"target": "service", "service_id": sid, "model": "sim-model"}}}, headers=self.auth)
        self.assertEqual(r.status_code, 200, r.text)
        self.http.put("/v1/settings", json={"auto_fallback": True}, headers=self.auth)
        self.check(), self.check()
        body = self.check()
        self.assertEqual(self.fake.ai_routes["pipeline_llm"]["target_type"], "conversation")
        self.assertEqual(body["fallbacks"][0], {**body["fallbacks"][0], "job": "memory", "to": "language"})
        self.assertEqual(self.llm_target(), "provider", "Language itself was fine and stays put")

    def test_codie_reporting_a_newer_error_for_the_job(self):
        self.check()
        profile_id = next(iter(self.fake.ai_profiles))
        self.fake.ai_last_error = {"profile_id": profile_id, "code": "NETWORK_ERROR", "message": "dial tcp: i/o timeout",
                                   "occurred_at_ms": 1}  # CODIE's clock may differ from ours
        h = self.check()["health"]["llm"]
        self.assertEqual(h["state"], "error")
        self.assertIn("i/o timeout", h["detail"])
        self.assertEqual(self.check()["health"]["llm"]["state"], "ok")  # an old record doesn't count again


class LeaseTests(ServiceCase):
    def setUp(self):
        super().setUp()
        self.svc = self.app.state.service
        self.device_id = self.pair("codie-a.test")
        self.fake = self.rig.by_id[self.device_id]

    def put(self, body):
        return self.http.put(f"/v1/devices/{self.device_id}/in-charge", json=body, headers=self.auth)

    def test_an_app_that_stops_checking_in_hands_back_to_codie(self):
        r = self.put({"who": "app", "lease_s": 10}).json()
        self.assertEqual(r["lease"]["lease_s"], 10)
        self.assertFalse(self.fake.proactive["enabled"])
        beat = self.http.post(f"/v1/devices/{self.device_id}/in-charge/heartbeat", headers=self.auth)
        self.assertEqual(beat.status_code, 200)
        self.svc.leases[self.device_id]["expires_at"] = time.time() - 1  # the app went quiet
        self.http.portal.call(self.svc.check_leases)
        status = self.http.get(f"/v1/devices/{self.device_id}/routing", headers=self.auth).json()
        self.assertEqual(status["in_charge"], "codie")
        self.assertEqual(status["handback"]["reason"], "app_timeout")
        self.assertIsNone(status["lease"])
        self.assertTrue(self.fake.proactive["enabled"])
        self.assertEqual(self.http.post(f"/v1/devices/{self.device_id}/in-charge/heartbeat", headers=self.auth).status_code, 409)

    def test_lease_limits_and_no_lease_for_the_setup_page_toggle(self):
        self.assertEqual(self.put({"who": "app", "lease_s": 2}).status_code, 400)
        self.assertEqual(self.put({"who": "app", "lease_s": "30"}).status_code, 400)
        self.assertIsNone(self.put({"who": "app"}).json()["lease"])  # a person's choice on the page doesn't expire
        self.http.portal.call(self.svc.check_leases)
        self.assertEqual(self.http.get(f"/v1/devices/{self.device_id}/routing", headers=self.auth).json()["in_charge"], "app")

    def test_host_lease_helper(self):
        async def use():
            transport = httpx.ASGITransport(app=self.app)
            async with HostLease("http://testserver", self.rig.settings.token, self.device_id, lease_s=10,
                                 transport=transport) as lease:
                inside = self.svc.lease_info(self.device_id)
                beat = await lease.heartbeat()
            return inside, beat
        inside, beat = self.http.portal.call(use)
        self.assertEqual(inside["lease_s"], 10)
        self.assertEqual(beat["in_charge"], "app")
        self.assertIsNone(self.svc.lease_info(self.device_id))  # exit hands control back
        self.assertEqual(self.svc.settings.mode, "provider")
