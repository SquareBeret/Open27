# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
#
# Copyright (c) 2026 Square Beret

"""Saved services store (CR7 step s1, validation v2)."""

from __future__ import annotations

import json
import os
import stat
import tempfile
import unittest
from pathlib import Path

from open27.provider import ServiceStore, is_local_address
from open27.transport import errors

KEY = "sk-store-secret-456"


class ServiceStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "services.json"
        self.store = ServiceStore(self.path)

    def tearDown(self):
        self.tmp.cleanup()

    def test_round_trip_never_returns_the_key(self):
        s = self.store.create("xai", "Grok", api_key=KEY)
        self.assertTrue(s["has_key"])
        self.assertNotIn("api_key", s)
        self.assertEqual(self.store.get(s["id"])["name"], "Grok")
        listed = self.store.list()
        self.assertEqual([x["id"] for x in listed], [s["id"]])
        self.assertNotIn(KEY, json.dumps(listed))
        self.assertNotIn(KEY, repr(self.store))
        self.assertEqual(self.store.key(s["id"]), KEY)
        # a second process sees the same data
        self.assertEqual(ServiceStore(self.path).key(s["id"]), KEY)

    def test_update_keeps_replaces_or_removes_the_key(self):
        s = self.store.create("custom_openai_compatible", "Ollama", base_url="http://192.168.1.20:11434/v1/")
        self.assertEqual(s["base_url"], "http://192.168.1.20:11434/v1")
        self.assertFalse(s["has_key"])
        self.store.update(s["id"], api_key=KEY)
        self.assertEqual(self.store.key(s["id"]), KEY)
        self.store.update(s["id"], name="Ollama (desk)")
        self.assertEqual(self.store.key(s["id"]), KEY, "None keeps the key")
        self.assertEqual(self.store.get(s["id"])["name"], "Ollama (desk)")
        self.store.update(s["id"], api_key="")
        self.assertIsNone(self.store.key(s["id"]))

    def test_validation_and_delete(self):
        with self.assertRaises(errors.InvalidRequest):
            self.store.create("", "x")
        with self.assertRaises(errors.InvalidRequest):
            self.store.create("xai", "  ")
        with self.assertRaises(errors.InvalidRequest):
            self.store.get("missing")
        s = self.store.create("xai", "Grok", is_app=False)
        self.assertTrue(self.store.delete(s["id"]))
        self.assertFalse(self.store.delete(s["id"]))
        self.assertEqual(self.store.list(), [])

    def test_device_profile_mapping(self):
        a = self.store.create("xai", "Grok")
        self.store.remember_profile("dev1", a["id"], "p-1")
        self.assertEqual(self.store.profiles_for("dev1"), {a["id"]: "p-1"})
        self.assertEqual(self.store.profiles_for("dev2"), {})
        self.store.forget_profile("dev1", "p-1")
        self.assertEqual(self.store.profiles_for("dev1"), {})

    @unittest.skipUnless(os.name == "posix", "file mode is POSIX only")
    def test_file_is_owner_only(self):
        self.store.create("xai", "Grok", api_key=KEY)
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)


class ConfigurationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = ServiceStore(Path(self.tmp.name) / "services.json")

    def tearDown(self):
        self.tmp.cleanup()

    def test_save_list_delete_without_keys(self):
        gpt = self.store.create("openai", "GPT", api_key="sk-secret")
        c = self.store.save_configuration("Private evenings", {
            "llm": {"target": "service", "service_id": gpt["id"], "model": "gpt-4.1-mini"},
            "asr": {"target": "cloud"}}, "codie")
        self.assertEqual([x["name"] for x in self.store.configurations()], ["Private evenings"])
        self.assertEqual(self.store.configurations()[0]["problems"], {})
        self.assertNotIn("sk-secret", self.store.path.read_text(encoding="utf-8").split('"configurations"')[1])
        self.assertTrue(self.store.delete_configuration(c["id"]))
        self.assertFalse(self.store.delete_configuration(c["id"]))
        self.assertEqual(self.store.configurations(), [])

    def test_a_deleted_service_is_reported_per_job(self):
        local = self.store.create("custom_openai_compatible", "Ollama", base_url="http://127.0.0.1:11434/v1")
        self.store.save_configuration("Local", {"llm": {"target": "service", "service_id": local["id"], "model": "qwen3:14b"},
                                                "vlm": {"target": "cloud"}}, "app")
        self.store.delete(local["id"])
        problems = self.store.configurations()[0]["problems"]
        self.assertEqual(list(problems), ["llm"])

    def test_bad_input_is_refused(self):
        with self.assertRaises(errors.InvalidRequest):
            self.store.save_configuration("", {"llm": {"target": "cloud"}}, "codie")
        with self.assertRaises(errors.InvalidRequest):
            self.store.save_configuration("x", {"llm": {"target": "cloud"}}, "someone")
        with self.assertRaises(errors.InvalidRequest):
            self.store.save_configuration("x", {"speech": {"target": "cloud"}}, "codie")
        with self.assertRaises(errors.InvalidRequest):
            self.store.save_configuration("x", {"llm": {"target": "service"}}, "codie")


class LocalAddressTests(unittest.TestCase):
    def test_classification(self):
        for url in ("http://192.168.1.20:11434/v1", "http://10.0.0.5/v1", "http://127.0.0.1:8000", "http://desk.local:1234/v1",
                    "http://ollama:11434/v1", "http://[fe80::1]:80/v1"):
            self.assertTrue(is_local_address(url), url)
        for url in ("https://api.x.ai/v1", "https://8.8.8.8/v1", "", "https://api.openai.com/v1"):
            self.assertFalse(is_local_address(url), url)


if __name__ == "__main__":
    unittest.main()
