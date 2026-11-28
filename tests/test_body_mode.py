# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
#
# Copyright (c) 2026 Square Beret

"""Body mode against the simulated device (CR3 validations v0-v5)."""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path

from open27.body import Body
from open27.capabilities import CATALOG, capability_report
from open27.proactive import ProactiveControl
from open27.sim import FakeDevice
from open27.transport import errors, pairing
from open27.transport.client import DeviceClient
from open27.transport.events import EventStream
from open27.voice import CaptureFailed, Media, Recorder


async def no_sleep(_: float) -> None:
    await asyncio.sleep(0)


class BodyModeCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.device = FakeDevice()
        self.client = DeviceClient("codie.test", 8081, transport=self.device.transport())
        challenge = await pairing.request_pairing(self.client)
        await pairing.confirm_pairing(self.client, challenge, self.device.displayed_code)

    async def asyncTearDown(self):
        await self.client.aclose()


class InitialStateTests(BodyModeCase):
    async def test_subscribe_delivers_current_state_like_a_real_device(self):
        stream = EventStream(self.client, ["character_model", "chat_turn"], connect=self.device.events.connect)
        seen = []
        async for event in stream:
            seen.append((event.source, event.topic))
            if event.topic == "character_model":
                self.assertEqual(event.data["load_generation"], self.device.load_generation)
                await stream.close()
                break
        self.assertEqual(seen, [("open27", "connection.ready"), ("device", "character_model")])


class RecorderTests(BodyModeCase):
    async def test_capture_returns_wav_once(self):
        recorder = Recorder(self.client, sleep=no_sleep)
        capture = await recorder.record(2, correlation_id="cap-1")
        self.assertTrue(capture.audio.startswith(b"RIFF"))
        self.assertEqual(capture.correlation_id, "cap-1")
        with self.assertRaises(CaptureFailed) as ctx:
            await recorder.stop()
        self.assertEqual(ctx.exception.code, "NO_AUDIO")

    async def test_lost_stop_is_a_failed_capture_and_never_restarts(self):
        recorder = Recorder(self.client, sleep=no_sleep)
        await recorder.start()
        self.device.inject("timeout", path="/data/user/voice_clone/device_record/stop")
        with self.assertRaises(CaptureFailed) as ctx:
            await recorder.stop()
        self.assertEqual(ctx.exception.code, "CAPTURE_LOST")
        self.assertEqual(self.device.request_count("POST", "/v1/api/data/user/voice_clone/device_record/start"), 1)
        self.assertEqual(self.device.request_count("POST", "/v1/api/data/user/voice_clone/device_record/stop"), 1)


class PlaybackTests(BodyModeCase):
    WAV = b"RIFF0000WAVEfmt fake"

    async def test_completed(self):
        result = await Media(self.client, sleep=no_sleep).play(self.WAV, correlation_id="op-1")
        self.assertEqual((result.state, result.correlation_id), ("completed", "op-1"))
        session = next(iter(self.device.media.values()))
        self.assertEqual(session["request_id"], "op-1")
        self.assertEqual(session["_bytes"], len(self.WAV))

    async def test_accepted_without_waiting_then_cancelled(self):
        media = Media(self.client, sleep=no_sleep)
        self.device.media_mode = "hang"
        result = await media.play(self.WAV, wait=False, correlation_id="op-2")
        self.assertEqual(result.state, "accepted")
        cancelled = await media.cancel(result.session_id, correlation_id="op-2")
        self.assertEqual((cancelled.state, cancelled.correlation_id), ("cancelled", "op-2"))

    async def test_vanished_session_is_unknown(self):
        self.device.media_mode = "vanish"
        result = await Media(self.client, sleep=no_sleep).play(self.WAV, correlation_id="op-3")
        self.assertEqual((result.state, result.correlation_id), ("unknown", "op-3"))

    async def test_failed(self):
        self.device.media_mode = "fail"
        result = await Media(self.client, sleep=no_sleep).play(self.WAV)
        self.assertEqual(result.state, "failed")
        self.assertEqual(result.error["code"], "DECODE_FAILED")

    async def test_wait_timeout_leaves_it_accepted(self):
        self.device.media_mode = "hang"
        result = await Media(self.client, poll_interval=0.001).play(self.WAV, timeout=0.01)
        self.assertEqual(result.state, "accepted")

    async def test_multipart_upload_is_signed_with_the_multipart_payload_mode(self):
        # The simulator rejects a payload-mode mismatch, so success proves the mode and body hash.
        result = await Media(self.client, sleep=no_sleep).show_image(b"\x89PNG fake", "image/png", seconds=3)
        self.assertEqual(result.state, "accepted")


class ProactiveTests(BodyModeCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.tmp = tempfile.TemporaryDirectory()

    async def asyncTearDown(self):
        self.tmp.cleanup()
        await super().asyncTearDown()

    async def test_suspend_then_restore_is_identical(self):
        before = json.dumps(self.device.proactive, sort_keys=True)
        control = ProactiveControl(self.client, backup_dir=self.tmp.name)
        await control.suspend()
        self.assertFalse(self.device.proactive["enabled"])
        self.assertTrue(control.suspended())
        self.assertTrue(await control.restore())
        self.assertEqual(json.dumps(self.device.proactive, sort_keys=True), before)
        self.assertFalse(control.suspended())
        self.assertFalse(await control.restore())

    async def test_restore_after_a_crash_and_double_suspend(self):
        before = json.dumps(self.device.proactive, sort_keys=True)
        await ProactiveControl(self.client, backup_dir=self.tmp.name).suspend()
        await ProactiveControl(self.client, backup_dir=self.tmp.name).suspend()  # must not overwrite the original backup
        fresh = ProactiveControl(self.client, backup_dir=self.tmp.name)  # "after a crash"
        self.assertTrue(await fresh.restore())
        self.assertEqual(json.dumps(self.device.proactive, sort_keys=True), before)


class BodyControlTests(BodyModeCase):
    async def test_slot_switch_waits_for_loading(self):
        body = Body(self.client, sleep=no_sleep)
        model = await body.switch_slot(2)
        self.assertEqual(model["slot_number"], 2)
        self.assertFalse(model["loading"])

    async def test_slot_switch_reports_load_errors(self):
        self.device.fail_next_load = True
        with self.assertRaises(errors.Open27Error) as ctx:
            await Body(self.client, sleep=no_sleep).switch_slot(2)
        self.assertEqual(ctx.exception.code, "LOAD_ERROR")

    async def test_outfit_keeps_outfit_list(self):
        result = await Body(self.client).apply_outfit(3)
        self.assertEqual(result["selected_cloth"], 3)
        self.assertEqual(result["available_cloths"], "1,2,3")

    async def test_lights_and_screen(self):
        body = Body(self.client)
        self.assertFalse((await body.set_light_switch(music=False))["musicEnabled"])
        self.assertTrue((await body.light_switch())["enabled"])
        await body.apply_light("project_sim_1")
        self.assertEqual((await body.applied_light())["projectId"], "project_sim_1")
        await body.preview_light("project_sim_1")
        await body.stop_light_preview()
        self.assertEqual((await body.set_brightness(70))["level"], 70)
        with self.assertRaises(errors.InvalidRequest):
            await body.set_brightness(101)
        self.assertFalse((await body.set_screen(False))["on"])

    async def test_morph_preview_after_model_switch_fails_and_is_not_retried(self):
        body = Body(self.client, sleep=no_sleep)
        model = await body.model()
        ref = model["morphs"][0]["ref"]
        await body.preview_morph(ref, 0.8, model=model)
        self.assertEqual(self.device.morphs[0]["value"], 0.8)
        await body.switch_slot(2)
        path = "/v1/api/data/user/character/model/control"
        before = self.device.request_count("POST", path)
        with self.assertRaises(errors.ModelChanged):
            await body.preview_morph(ref, 0.5, model=model)  # stale model on purpose
        self.assertEqual(self.device.request_count("POST", path) - before, 1)
        await body.reset_morphs()

    async def test_animation_find_and_preview(self):
        body = Body(self.client)
        talk = await body.find_animations(context="talk")
        self.assertEqual([a["animation_id"] for a in talk], ["2"])
        await body.preview_animation("2")
        self.assertEqual(self.device.animation_previews, ["2"])
        await body.set_animation_preference("2", selection_boost="high", user_tags=["greeting"])
        self.assertEqual(self.device.animation_entries[1]["preference"]["selection_boost"], "high")
        with self.assertRaises(errors.InvalidRequest):
            await body.preview_animation("999")

    async def test_expression_test_always_releases_its_owner(self):
        body = Body(self.client, sleep=no_sleep)
        await body.test_expression("happy", seconds=0)
        self.assertEqual(self.device.expression_tests, ["happy"])
        self.assertEqual(self.device.expression_owner, "")

        with self.assertRaises(RuntimeError):
            async with body.expression_test("happy"):
                self.assertTrue(self.device.expression_owner)
                raise RuntimeError("caller failed mid-test")
        self.assertEqual(self.device.expression_owner, "")

        async def held():
            async with body.expression_test("happy", heartbeat_every=60):
                await asyncio.sleep(10)

        task = asyncio.create_task(held())
        while not self.device.expression_owner:
            await asyncio.sleep(0)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        for _ in range(5):
            await asyncio.sleep(0)
        self.assertEqual(self.device.expression_owner, "")

    async def test_unsupported_expression_channel_is_refused(self):
        with self.assertRaises(errors.Unsupported):
            await Body(self.client).test_expression("aa", seconds=0)


class CapabilityReportTests(BodyModeCase):
    async def test_every_capability_has_exactly_one_status(self):
        report = await capability_report(self.client, verification={"features": {}})  # logic, not today's data
        ids = [c["id"] for c in report["capabilities"]]
        self.assertEqual(sorted(ids), sorted(c.id for c in CATALOG))
        statuses = {c["id"]: c["status"] for c in report["capabilities"]}
        self.assertTrue(all(s in {"verified", "documented_untested", "unsupported"} for s in statuses.values()))
        self.assertEqual(statuses["animation.preview"], "documented_untested")
        self.assertEqual(statuses["movement.rotate"], "unsupported")
        self.assertEqual(statuses["animation.custom"], "unsupported")  # device flag lab.custom_animations is off

    async def test_verification_table_and_device_flags_change_status(self):
        self.device.feature_flags["lab.custom_animations"] = True
        table = {"api_version": "1.6.0", "features": {"animation.preview": {"status": "verified", "notes": "fw 261125204"}}}
        report = await capability_report(self.client, verification=table)
        statuses = {c["id"]: c for c in report["capabilities"]}
        self.assertEqual(statuses["animation.preview"]["status"], "verified")
        self.assertIn("fw 261125204", statuses["animation.preview"]["notes"])
        self.assertEqual(statuses["animation.custom"]["status"], "documented_untested")


if __name__ == "__main__":
    unittest.main()
