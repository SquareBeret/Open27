# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
#
# Copyright (c) 2026 Square Beret

"""Clean up recent chat history (CR25): what is flagged, scan changes nothing, apply removes only what was chosen."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from open27.provider import cleanup
from open27.transport import errors

from test_host import ServiceCase


def rec(chat_id, role, content, kind="text"):
    return {"chat_id": chat_id, "role": role, "content": content, "content_type": kind, "created_at": "2026-12-06T10:00:00Z"}


class FindProblemsTests(unittest.TestCase):
    def test_flags_formatting_empty_and_repeats_with_reasons(self):
        records = [
            rec("u1", "user", "hi"), rec("a1", "assistant", "Hello there, the *Ember Sweep* sensors are twitching 🌟"),
            rec("u2", "user", "and now?"), rec("a2", "assistant", "All quiet on the shelf tonight, nothing moving at all."),
            rec("u3", "user", "again?"), rec("a3", "assistant", "All quiet on the shelf tonight, nothing moving at all!"),
            rec("u4", "user", "?"), rec("a4", "assistant", "  🌫️💙  "),
            rec("u5", "user", "night"), rec("a5", "assistant", "Good night!"),
            rec("u6", "user", "night again"), rec("a6", "assistant", "Good night!"),
        ]
        found = {f["chat_id"]: f for f in cleanup.find_problems(records)}
        self.assertEqual(found["a1"]["reasons"], ["formatting"])
        self.assertNotIn("a2", found, "the first of a repeat is fine")
        self.assertEqual(found["a3"]["reasons"], ["repeat"])
        self.assertEqual(found["a4"]["reasons"], ["formatting", "empty"])
        self.assertNotIn("a6", found, "short stock replies may repeat")
        self.assertEqual(found["a1"]["answered"]["chat_id"], "u1")
        self.assertTrue(found["a1"]["why"])

    def test_user_system_and_non_text_records_are_never_flagged(self):
        records = [rec("u1", "user", "**bold** 😀"), rec("s1", "system", "*note*"),
                   rec("e1", "assistant", "*event*", kind="interaction_event"), rec("a1", "assistant", "Fine, thanks.")]
        self.assertEqual(cleanup.find_problems(records), [])

    def test_answered_is_only_the_user_message_just_before(self):
        records = [rec("u1", "user", "q"), rec("a1", "assistant", "Plain answer here."), rec("a2", "assistant", "*extra*")]
        self.assertIsNone(cleanup.find_problems(records)[0]["answered"])


class StubClient:
    """The three device calls the clean-up uses, over a list of records (oldest first)."""

    def __init__(self, records, slot=5, page=3):
        self.records, self.slot, self.page = list(records), slot, page
        self.deleted, self.backup_seen, self.fail_after = [], [], None
        self.backup_dir: Path | None = None

    async def current_slot(self):
        return self.slot

    async def chat_history_page(self, slot, *, limit=100, cursor=None):
        end = int(cursor) if cursor else len(self.records)
        start = max(0, end - min(limit, self.page))
        return {"items": self.records[start:end], "has_more": start > 0, "next_cursor": str(start) if start else ""}

    async def delete_chat_items(self, slot, chat_ids):
        if self.backup_dir is not None:
            self.backup_seen.append(any(self.backup_dir.glob("removed-*.json")))
        if self.fail_after is not None and len(self.deleted) >= self.fail_after:
            raise errors.Conflict("busy", status=409)
        self.deleted.append(list(chat_ids))
        self.records = [r for r in self.records if r["chat_id"] not in chat_ids]
        return {"success": True, "deleted_chat_ids": list(chat_ids)}


class ScanApplyTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name) / "cleanup"

    def tearDown(self):
        self.tmp.cleanup()

    async def test_scan_reads_across_pages_and_changes_nothing(self):
        client = StubClient([rec(f"a{i}", "assistant", f"Reply number {i} *with markdown*") for i in range(10)])
        result = await cleanup.scan(client, limit=7)
        self.assertEqual(result["slot"], 5)
        self.assertGreaterEqual(result["checked"], 7)
        self.assertEqual([f["chat_id"] for f in result["found"]][-1], "a9", "oldest first, newest last")
        self.assertNotIn("a0", [f["chat_id"] for f in result["found"]], "only the recent records")
        self.assertEqual(client.deleted, [])

    async def test_apply_backs_up_first_then_deletes_only_the_chosen_ids(self):
        client = StubClient([rec("u1", "user", "q"), rec("a1", "assistant", "*one*"), rec("a2", "assistant", "two")])
        client.backup_dir = self.dir
        result = await cleanup.apply(client, ["a1", "a1"], slot=5, limit=200, backup_dir=self.dir)
        self.assertEqual(result["removed"], 1)
        self.assertEqual(client.deleted, [["a1"]])
        self.assertEqual(client.backup_seen, [True], "the backup exists before the first delete")
        saved = json.loads(Path(result["backup"]).read_text(encoding="utf-8"))
        self.assertEqual([r["content"] for r in saved["records"]], ["*one*"])

    async def test_apply_deletes_in_batches_of_500(self):
        client = StubClient([rec(f"a{i}", "assistant", "*x*") for i in range(620)], page=100)
        result = await cleanup.apply(client, [f"a{i}" for i in range(620)], slot=5, limit=1000, backup_dir=self.dir)
        self.assertEqual(result["removed"], 620)
        self.assertEqual([len(b) for b in client.deleted], [500, 120])

    async def test_apply_refuses_when_the_slot_changed_or_a_message_is_gone(self):
        client = StubClient([rec("a1", "assistant", "*one*")], slot=4)
        with self.assertRaises(errors.Conflict):
            await cleanup.apply(client, ["a1"], slot=5, limit=200, backup_dir=self.dir)
        client.slot = 5
        with self.assertRaises(errors.Conflict):
            await cleanup.apply(client, ["a1", "nope"], slot=5, limit=200, backup_dir=self.dir)
        self.assertEqual(client.deleted, [])
        self.assertFalse(self.dir.exists(), "nothing saved when nothing is deleted")

    async def test_a_refusal_part_way_reports_what_was_and_wasnt_removed(self):
        client = StubClient([rec(f"a{i}", "assistant", "*x*") for i in range(600)], page=100)
        client.fail_after = 1
        result = await cleanup.apply(client, [f"a{i}" for i in range(600)], slot=5, limit=1000, backup_dir=self.dir)
        self.assertEqual((result["removed"], result["not_removed"]), (500, 100))
        self.assertEqual(result["error"]["message"], "busy")


class HostCleanupTests(ServiceCase):
    def test_scan_then_apply_through_the_service(self):
        device_id = self.pair("codie-a.test")
        fake = self.rig.by_id[device_id]
        fake.add_chat("user", "hello")
        bad = fake.add_chat("assistant", "Hi! The *Ember Sweep* art is glowing 🌟")
        fake.add_chat("user", "and you?")
        good = fake.add_chat("assistant", "Doing fine, thanks for asking.")
        path = f"/v1/devices/{device_id}/history-cleanup"
        self.assertEqual(self.http.post(path + "/scan").status_code, 401)
        scan = self.http.post(path + "/scan", headers=self.auth)
        self.assertEqual(scan.status_code, 200, scan.text)
        body = scan.json()
        self.assertEqual([f["chat_id"] for f in body["found"]], [bad])
        self.assertEqual(len(fake.chat), 4, "scan changes nothing")
        self.assertEqual(self.http.post(path + "/scan", json={"limit": 0}, headers=self.auth).status_code, 400)
        self.assertEqual(self.http.post(path + "/apply", json={"chat_ids": [], "slot": body["slot"]}, headers=self.auth).status_code, 400)
        r = self.http.post(path + "/apply", json={"chat_ids": [bad], "slot": body["slot"]}, headers=self.auth)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["removed"], 1)
        self.assertTrue(Path(r.json()["backup"]).exists())
        self.assertEqual([c["chat_id"] for c in fake.chat if c["role"] == "assistant"], [good])
        log = self.http.get(f"/v1/log?device_id={device_id}", headers=self.auth).json()["entries"]
        self.assertTrue(any("Removed 1 message from CODIE's recent chat history" in e["message"] for e in log))

    def test_busy_device_removes_nothing_and_says_so(self):
        device_id = self.pair("codie-a.test")
        fake = self.rig.by_id[device_id]
        bad = fake.add_chat("assistant", "*shout*")
        fake.conversation_state = "Speaking"
        r = self.http.post(f"/v1/devices/{device_id}/history-cleanup/apply", json={"chat_ids": [bad], "slot": fake.slot},
                           headers=self.auth)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual((r.json()["removed"], r.json()["not_removed"]), (0, 1))
        self.assertEqual(len(fake.chat), 1)


if __name__ == "__main__":
    unittest.main()
