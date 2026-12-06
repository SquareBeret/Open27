# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
#
# Copyright (c) 2026 Square Beret

"""Native text-turn host contract, without contacting hardware or a model (CR13)."""
import asyncio
import base64
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from open27.host.api import Device
from open27.sim import FakeDevice
from open27.transport import errors, pairing
from open27.transport.client import DeviceClient


class AgentMessageTests(unittest.IsolatedAsyncioTestCase):
    def rig(self, states):
        return SimpleNamespace(
            device_id="codie", body=SimpleNamespace(current_slot=AsyncMock(return_value={"slot_number": 2})),
            client=SimpleNamespace(post=AsyncMock(return_value=SimpleNamespace(data=states[0])),
                                   get=AsyncMock(side_effect=[SimpleNamespace(data=s) for s in states[1:]])))

    async def test_waits_for_completion_and_uses_non_intrusive_defaults(self):
        d = self.rig([{"turn_id": "turn/1", "state": "thinking"}, {"turn_id": "turn/1", "state": "completed", "assistant_text": "Hello Althea"}])
        with patch("open27.host.api.asyncio.sleep", new=AsyncMock()):
            r = await Device.command(d, "agent.message", {"text": "Althea: Hello CODIE"}, correlation_id="O-123")
        self.assertEqual(r.state, "completed")
        self.assertEqual(r.data["text"], "Hello Althea")
        body = d.client.post.call_args.kwargs["json"]
        self.assertEqual((body["retention"], body["tools"], body["interrupt"], body["output"]), ("none", "none", False, {"speech": "none"}))
        self.assertEqual(body["slot"], 2)
        self.assertEqual(d.client.get.call_args.args[0], "/data/user/chat/turns/turn%2F1")

    async def test_status_loss_is_unknown_and_never_reposts(self):
        d = self.rig([{"turn_id": "t", "state": "thinking"}])
        d.client.get.side_effect = errors.DeviceOffline("offline")
        with patch("open27.host.api.asyncio.sleep", new=AsyncMock()):
            r = await Device.command(d, "agent.message", {"text": "Hello"})
        self.assertEqual(r.state, "unknown")
        d.client.post.assert_awaited_once()

    async def test_invalid_text_is_rejected_before_any_device_call(self):
        for text in [None, "", " ", "x" * 4001]:
            d = self.rig([{}])
            r = await Device.command(d, "agent.message", {"text": text})
            self.assertEqual(r.state, "failed")
            d.body.current_slot.assert_not_awaited()
            d.client.post.assert_not_awaited()

    async def test_native_failure_is_not_success(self):
        d = self.rig([{"turn_id": "t", "state": "failed", "error": {"code": "DEVICE_BUSY"}}])
        r = await Device.command(d, "agent.message", {"text": "Hello"})
        self.assertEqual(r.state, "failed")
        self.assertEqual(r.error["code"], "DEVICE_BUSY")

    async def test_submission_timeout_is_unknown_not_failed_or_retried(self):
        d = self.rig([{}])
        d.client.post.side_effect = errors.RequestTimeout("timeout")
        r = await Device.command(d, "agent.message", {"text": "Hello"})
        self.assertEqual(r.state, "unknown")
        d.client.post.assert_awaited_once()


_real_sleep = asyncio.sleep


async def _instant(_: float) -> None:
    await _real_sleep(0)


class SimulatedCooperationTests(unittest.IsolatedAsyncioTestCase):
    """CR13 hooks against the simulated device: options, state, cancel, speech, media status."""

    async def asyncSetUp(self):
        self.fake = FakeDevice()
        client = DeviceClient("codie.test", 8081, transport=self.fake.transport())
        creds = await pairing.confirm_pairing(client, await pairing.request_pairing(client), self.fake.displayed_code)
        await client.aclose()
        self.device = Device(creds, transport=self.fake.transport())
        sleep = patch("open27.host.api.asyncio.sleep", new=_instant)
        sleep.start()
        self.addCleanup(sleep.stop)

    async def asyncTearDown(self):
        await self.device.close()

    async def run_cmd(self, name, params=None, cid=None):
        return await self.device.command(name, params or {}, correlation_id=cid)

    async def test_defaults_keep_nothing_and_reply_comes_back(self):
        r = await self.run_cmd("agent.message", {"text": "[Althea] hello"})
        self.assertEqual(r.state, "completed")
        self.assertIn("hello", r.data["text"])
        self.assertEqual((self.fake.chat_history, self.fake.memory_cards), ([], []))

    async def test_retention_options_reach_history_and_memory(self):
        await self.run_cmd("agent.message", {"text": "keep in chat", "retention": "chat"})
        self.assertEqual(len(self.fake.chat_history), 2)
        self.assertEqual(self.fake.memory_cards, [])
        await self.run_cmd("agent.message", {"text": "remember this", "retention": "full"})
        self.assertEqual(len(self.fake.memory_cards), 1)

    async def test_speech_and_tools_are_passed_through(self):
        r = await self.run_cmd("agent.message", {"text": "say it", "speech": "device", "tools": "all"})
        self.assertEqual(r.state, "completed")
        turn = self.fake.turns[r.data["turn_id"]]
        self.assertEqual((turn["output"]["speech"], turn["_tools"]), ("device", "all"))

    async def test_invalid_options_fail_before_any_device_call(self):
        before = len(self.fake.requests)
        for params in ({"retention": "forever"}, {"speech": "client"}, {"tools": "some"}, {"timeout": 1}, {"timeout": True}):
            r = await self.run_cmd("agent.message", {"text": "hi", **params})
            self.assertEqual(r.state, "failed", params)
            self.assertEqual(r.error["kind"], "invalid")
        self.assertEqual(len(self.fake.requests), before)

    async def test_busy_device_fails_without_interrupting(self):
        self.fake.conversation_state = "Talking"
        r = await self.run_cmd("agent.message", {"text": "hello?"})
        self.assertEqual(r.state, "failed")
        self.assertEqual(r.error["code"], "DEVICE_BUSY")

    async def test_conversation_state(self):
        self.fake.conversation_state = "Thinking"
        r = await self.run_cmd("conversation.state")
        self.assertEqual((r.state, r.data["state"]), ("completed", "Thinking"))

    async def test_pending_turn_is_unknown_then_status_and_cancel_resolve_it(self):
        self.fake.chat_mode = "hang"
        r = await self.run_cmd("agent.message", {"text": "long one", "timeout": 5}, cid="hang-1")
        self.assertEqual(r.state, "unknown")
        turn_id = r.data["turn_id"]
        self.assertEqual(self.fake.request_count("POST", "/v1/api/data/user/chat/turns"), 1)  # never reposted
        status = await self.run_cmd("agent.status", {"turn_id": turn_id})
        self.assertEqual(status.state, "accepted")
        cancelled = await self.run_cmd("agent.cancel", {"turn_id": turn_id})
        self.assertEqual(cancelled.state, "cancelled")

    async def test_cancel_of_a_finished_turn_reports_how_it_finished(self):
        r = await self.run_cmd("agent.message", {"text": "quick"})
        again = await self.run_cmd("agent.cancel", {"turn_id": r.data["turn_id"]})
        self.assertEqual(again.state, "completed")

    async def test_unknown_turn_is_unknown_not_failed(self):
        for name in ("agent.status", "agent.cancel"):
            r = await self.run_cmd(name, {"turn_id": "turn_missing"})
            self.assertEqual(r.state, "unknown", name)
        r = await self.run_cmd("agent.cancel", {})
        self.assertEqual(r.state, "failed")

    async def test_voice_say_speaks_without_touching_history(self):
        r = await self.run_cmd("voice.say", {"text": "Exactly these words."})
        self.assertEqual(r.state, "completed")
        self.assertEqual(self.fake.chat_history, [])
        self.assertEqual(self.fake.utterances[r.data["utterance_id"]]["text"], "Exactly these words.")

    async def test_voice_say_without_wait_then_status_and_cancel(self):
        self.fake.utterance_mode = "hang"
        r = await self.run_cmd("voice.say", {"text": "hold on", "wait": False})
        self.assertEqual(r.state, "accepted")
        uid = r.data["utterance_id"]
        self.assertEqual((await self.run_cmd("voice.say.status", {"utterance_id": uid})).state, "accepted")
        self.assertEqual((await self.run_cmd("voice.say.cancel", {"utterance_id": uid})).state, "cancelled")

    async def test_voice_say_busy_and_lost_submission(self):
        self.fake.conversation_state = "Talking"
        r = await self.run_cmd("voice.say", {"text": "hi"})
        self.assertEqual((r.state, r.error["kind"]), ("failed", "busy"))
        self.fake.conversation_state = "Idle"
        self.fake.inject("timeout", path="/data/user/tts/utterances")
        before = self.fake.request_count("POST", "/v1/api/data/user/tts/utterances")
        r = await self.run_cmd("voice.say", {"text": "hi"})
        self.assertEqual(r.state, "unknown")
        self.assertEqual(self.fake.request_count("POST", "/v1/api/data/user/tts/utterances"), before + 1)

    async def test_same_correlation_id_reuses_the_native_task(self):
        first = await self.run_cmd("voice.say", {"text": "once"}, cid="same")
        second = await self.run_cmd("voice.say", {"text": "once"}, cid="same")
        self.assertEqual(first.data["utterance_id"], second.data["utterance_id"])
        changed = await self.run_cmd("voice.say", {"text": "different"}, cid="same")
        self.assertEqual((changed.state, changed.error["kind"]), ("failed", "conflict"))

    async def test_media_status_reports_a_session_after_accepted(self):
        self.fake.media_mode = "hang"
        wav = base64.b64encode(b"RIFF0000WAVE").decode()
        played = await self.run_cmd("voice.play", {"audio_base64": wav, "wait": False})
        self.assertEqual(played.state, "accepted")
        sid = played.data["session_id"]
        self.assertEqual((await self.run_cmd("media.status", {"session_id": sid})).state, "accepted")
        self.fake.media_mode = "complete"
        self.assertEqual((await self.run_cmd("media.status", {"session_id": sid})).state, "completed")
        self.assertEqual((await self.run_cmd("media.status", {"session_id": "gone"})).state, "unknown")
