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
        self.assertEqual(caps()["lights.switch"]["status"], "documented_untested")
        check = self.http.post(f"/v1/devices/{device_id}/checks/lights", headers=self.auth).json()
        self.assertEqual((check["state"], check["confirms"]), ("completed", ["lights.switch"]))
        self.assertTrue(self.rig.by_id["dev-a"].lights["enabled"])  # blinked and restored
        r = self.http.post(f"/v1/devices/{device_id}/confirmations", json={"capabilities": check["confirms"], "works": True}, headers=self.auth)
        self.assertEqual(r.status_code, 200)
        after = caps()["lights.switch"]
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
        self.assertIsNone(launcher._health(9))
        self.assertFalse(launcher._port_busy(9))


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


if __name__ == "__main__":
    unittest.main()
