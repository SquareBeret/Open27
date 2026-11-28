# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
#
# Copyright (c) 2026 Square Beret

"""Transport tests against the simulated device (CR1 validations v3-v6)."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import os
import tempfile
import unittest
from pathlib import Path

import httpx

from open27.credentials import CredentialStore, DeviceCredentials, default_config_dir, redact
from open27.sim import FakeDevice
from open27.transport import errors, pairing, signing
from open27.transport.client import DeviceClient
from open27.transport.events import EventStream

HOST, PORT = "codie.test", 8080


async def paired(device: FakeDevice, **kwargs) -> DeviceClient:
    client = DeviceClient(HOST, PORT, transport=device.transport(), **kwargs)
    challenge = await pairing.request_pairing(client)
    await pairing.confirm_pairing(client, challenge, device.displayed_code)
    return client


class SigningTests(unittest.TestCase):
    def test_canonical_string_and_signature_match_the_spec(self):
        secret, user = "s3cret", "user-1"
        body = b'{"brightness":40}'
        parts = signing.sign(secret, user, "put", "/v1/api/data/user/device/brightness?x=1",
                             body=body, payload_mode="json", now=1_700_000_000, nonce="abc123")
        expected_canonical = "|".join([
            "PUT", "/v1/api/data/user/device/brightness", "1700000000", "abc123", "json",
            hashlib.sha256(body).hexdigest(), user,
        ])
        expected = hmac.new(secret.encode(), expected_canonical.encode(), hashlib.sha256).hexdigest()
        self.assertEqual(parts.signature, expected)
        self.assertEqual(parts.body_hash, hashlib.sha256(body).hexdigest())

    def test_empty_body_uses_the_empty_byte_hash_and_path_is_url_decoded(self):
        parts = signing.sign("k", "u", "GET", "/v1/api/a%20b", payload_mode="empty", now=1, nonce="n")
        self.assertEqual(parts.body_hash, signing.EMPTY_BODY_HASH)
        canonical = signing.canonical_string("GET", "/v1/api/a%20b", "1", "n", "empty", signing.EMPTY_BODY_HASH, "u")
        self.assertIn("|/v1/api/a b|", canonical)

    def test_nonce_rules(self):
        for bad in ("", "a|b", "a\nb", "x" * 129):
            with self.assertRaises(ValueError):
                signing.canonical_string("GET", "/", "1", bad, "empty", signing.EMPTY_BODY_HASH, "u")

    def test_websocket_query_signing_uses_the_profile_names(self):
        profile = signing.SigningProfile(ws_params={**signing.DEFAULT_PROFILE.ws_params, "sig": "X-Local-Sig"})
        parts = signing.sign("k", "u", "GET", "/v1/ws/events", payload_mode="empty", now=1, nonce="n")
        query = signing.signed_query(parts, "u", "sess", profile)
        self.assertEqual(query["X-Local-Sig"], parts.signature)
        self.assertEqual(query["session_id"], "sess")


class SimulatorRejectionTests(unittest.IsolatedAsyncioTestCase):
    """The simulator enforces the signing rules, so client bugs show up in tests."""

    async def asyncSetUp(self):
        self.device = FakeDevice()
        self.client = await paired(self.device)
        self.creds = self.client.credentials
        self.raw = httpx.AsyncClient(base_url=f"http://{HOST}:{PORT}", transport=self.device.transport())

    async def asyncTearDown(self):
        await self.client.aclose()
        await self.raw.aclose()

    async def send(self, *, nonce="fixed-nonce", now=None, body=b"", claimed_body=None, mode="empty"):
        path = "/v1/api/data/user/system"
        parts = signing.sign(self.creds.local_secret, self.creds.user_id, "GET", path,
                             body=claimed_body if claimed_body is not None else body,
                             payload_mode=mode, now=now if now is not None else self.device.clock(), nonce=nonce)
        headers = signing.signed_headers(parts, self.creds.user_id)
        return await self.raw.request("GET", path, content=body or None, headers=headers)

    async def test_reused_nonce_is_rejected(self):
        self.assertEqual((await self.send()).status_code, 200)
        response = await self.send()
        self.assertEqual(response.json()["code"], "NONCE_REUSED")

    async def test_wrong_body_hash_is_rejected(self):
        response = await self.send(nonce="n2", body=b"{}", claimed_body=b"[]", mode="json")
        self.assertEqual(response.json()["code"], "INVALID_BODY")

    async def test_stale_timestamp_is_rejected(self):
        response = await self.send(nonce="n3", now=self.device.clock() - 301)
        self.assertEqual(response.json()["code"], "REQUEST_EXPIRED")


class PairingAndErrorTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.device = FakeDevice()
        self.tmp = tempfile.TemporaryDirectory()
        self.store = CredentialStore(Path(self.tmp.name) / "credentials.json")

    async def asyncTearDown(self):
        self.tmp.cleanup()

    async def test_pair_use_and_unpair(self):
        client = await paired(self.device)
        try:
            self.store.save(client.credentials)
            stored = self.store.get(self.device.device_id)
            self.assertEqual(stored.local_secret, client.credentials.local_secret)
            result = await client.get("/data/user/system", correlation_id="op-1")
            self.assertEqual(result.correlation_id, "op-1")
            self.assertEqual(result.data["user_id"], self.device.user_id)
            self.assertIn("capabilities", result.data)
            write = await client.put("/data/user/device/brightness", json={"level": 30})
            self.assertEqual(write.data, {"level": 30, "writable": True})
            self.assertTrue(pairing.unpair(self.store, self.device.device_id))
            self.assertIsNone(self.store.get(self.device.device_id))
        finally:
            await client.aclose()

    async def test_wrong_code_and_cancel(self):
        async with DeviceClient(HOST, PORT, transport=self.device.transport()) as client:
            challenge = await pairing.request_pairing(client)
            wrong = "000000" if self.device.displayed_code != "000000" else "111111"
            with self.assertRaises(errors.Open27Error):
                await pairing.confirm_pairing(client, challenge, wrong)
            with self.assertRaises(errors.InvalidRequest):
                await pairing.confirm_pairing(client, challenge, "12ab")
            self.assertTrue(await pairing.cancel_pairing(client, challenge))
            self.assertIsNone(self.device.displayed_code)

    async def test_pairing_needs_a_logged_in_device(self):
        self.device.logged_in = False
        async with DeviceClient(HOST, PORT, transport=self.device.transport()) as client:
            with self.assertRaises(errors.Unauthorized):
                await pairing.request_pairing(client)

    async def test_revoked_pairing_fails_clearly_without_retries(self):
        client = await paired(self.device)
        try:
            self.device.revoke()
            before = self.device.request_count("GET", "/v1/api/data/user/system")
            with self.assertRaises(errors.PairingRevoked) as ctx:
                await client.get("/data/user/system")
            self.assertEqual(ctx.exception.code, "LOCAL_SECRET_MISMATCH")
            self.assertEqual(self.device.request_count("GET", "/v1/api/data/user/system") - before, 1)
        finally:
            await client.aclose()

    async def test_unpaired_client_refuses_signed_calls(self):
        async with DeviceClient(HOST, PORT, transport=self.device.transport()) as client:
            with self.assertRaises(errors.Unauthorized):
                await client.get("/data/user/system")

    async def test_session_scope_sends_session_id_and_expires(self):
        async with DeviceClient(HOST, PORT, transport=self.device.transport()) as client:
            challenge = await pairing.request_pairing(client)
            creds = await pairing.confirm_pairing(client, challenge, self.device.displayed_code, scope="session")
            self.assertTrue(creds.local_session_id)
            self.assertEqual((await client.get("/data/user/system")).status_code, 200)
            self.device.expire_sessions()
            with self.assertRaises(errors.Unauthorized) as ctx:
                await client.get("/data/user/system")
            self.assertEqual(ctx.exception.code, "LOCAL_SESSION_EXPIRED")

    async def test_offline_busy_and_timeout_map_to_typed_errors(self):
        client = await paired(self.device)
        try:
            self.device.inject("offline", count=2)
            with self.assertRaises(errors.DeviceOffline):
                await client.get("/data/user/system")
            self.device.inject("busy")
            with self.assertRaises(errors.DeviceBusy) as busy:
                await client.get("/data/user/system")
            self.assertTrue(busy.exception.retryable)
            self.device.inject("timeout", count=2)
            with self.assertRaises(errors.RequestTimeout):
                await client.get("/data/user/system")
            self.device.inject("error", status=409, code="MODEL_CHANGED")
            with self.assertRaises(errors.ModelChanged):
                await client.get("/data/user/system")
        finally:
            await client.aclose()

    async def test_writes_are_never_retried_but_reads_retry_once(self):
        client = await paired(self.device)
        path = "/v1/api/data/user/device/brightness"
        try:
            self.device.inject("timeout")
            with self.assertRaises(errors.RequestTimeout) as ctx:
                await client.put("/data/user/device/brightness", json={"level": 10})
            self.assertIn("not retried", ctx.exception.message)
            self.assertEqual(self.device.request_count("PUT", path), 1)
            self.device.inject("offline")
            result = await client.get("/data/user/device/brightness")
            self.assertEqual(result.status_code, 200)
            self.assertEqual(self.device.request_count("GET", path), 2)
        finally:
            await client.aclose()

    async def test_clock_skew_is_reported_with_its_offset(self):
        client = await paired(self.device)
        try:
            client.clock = lambda: self.device.clock() + 1000
            with self.assertRaises(errors.ClockSkew) as ctx:
                await client.get("/data/user/system")
            self.assertAlmostEqual(ctx.exception.offset_seconds, -1000, delta=5)
        finally:
            await client.aclose()

    async def test_keepalive_pings_only_after_a_quiet_period(self):
        now = [1000.0]
        client = await paired(self.device, clock=lambda: now[0], quiet_after=20)
        self.device.clock = lambda: now[0]
        try:
            await client.get("/data/user/system")
            self.assertFalse(await client.keepalive())
            now[0] += 25
            self.assertTrue(await client.keepalive())
            self.assertEqual(self.device.request_count("GET", "/v1/api/auth/ping"), 1)
        finally:
            await client.aclose()


class EventTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.device = FakeDevice()
        self.client = await paired(self.device)

    async def asyncTearDown(self):
        await self.client.aclose()

    async def test_resubscribe_and_recover_before_new_events(self):
        log: list[str] = []

        async def recover():
            log.append("recover")
            # An event arriving during recovery must only be delivered afterwards.
            self.device.events.emit("chat_turn", {"n": 2})

        stream = EventStream(self.client, ["chat_turn"], on_recover=recover,
                             connect=self.device.events.connect, reconnect_delays=(0.01,))

        async def consume():
            async for event in stream:
                log.append(f"{event.source}:{event.topic}:{(event.data or {}).get('n', '')}")
                if event.topic == "connection.ready":
                    self.device.events.emit("chat_turn", {"n": 1})
                elif event.topic == "chat_turn" and event.data["n"] == 1:
                    self.device.events.drop_all()
                elif event.topic == "chat_turn" and event.data["n"] == 2:
                    await stream.close()
                    return

        await asyncio.wait_for(consume(), 5)
        self.assertEqual(log, [
            "open27:connection.ready:",
            "device:chat_turn:1",
            "open27:connection.lost:",
            "recover",
            "open27:connection.recovered:",
            "device:chat_turn:2",
        ])
        self.assertEqual(self.device.events.connect_count, 2)

    async def test_revoked_credentials_stop_the_stream(self):
        self.device.revoke()
        stream = EventStream(self.client, ["chat_turn"], connect=self.device.events.connect)
        seen = []
        with self.assertRaises(errors.PairingRevoked):
            async for event in stream:
                seen.append(event.topic)
        self.assertEqual(seen, ["pairing.revoked"])

    async def test_unknown_topics_are_rejected_locally(self):
        with self.assertRaises(errors.InvalidRequest):
            EventStream(self.client, ["not_a_topic"])


class SecretHandlingTests(unittest.IsolatedAsyncioTestCase):
    async def test_secrets_stay_out_of_repr_errors_and_logs(self):
        device = FakeDevice()
        with self.assertLogs(level=logging.DEBUG) as captured:
            logging.getLogger("open27-test").debug("start")
            client = await paired(device)
            secret = client.credentials.local_secret
            device.revoke()
            try:
                await client.get("/data/user/system")
            except errors.Open27Error as exc:
                self.assertNotIn(secret, str(exc))
                self.assertNotIn(secret, repr(exc))
            await client.aclose()
        self.assertNotIn(secret, repr(client.credentials))
        self.assertNotIn(secret, "\n".join(captured.output))
        self.assertEqual(redact(f"key={secret}", [secret]), "key=***")

    def test_default_store_is_outside_the_repository(self):
        repo = Path(__file__).resolve().parents[1]
        os.environ.pop("OPEN27_CONFIG_DIR", None)
        self.assertNotIn(str(repo), str(default_config_dir().resolve()))

    def test_store_round_trip(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = CredentialStore(Path(tmp) / "c.json")
            creds = DeviceCredentials("d1", "h", 80, "u", "secret-value")
            store.save(creds)
            self.assertEqual(store.get("d1"), creds)
            self.assertEqual([c.device_id for c in store.list()], ["d1"])
            self.assertTrue(store.remove("d1"))
            self.assertFalse(store.remove("d1"))


if __name__ == "__main__":
    unittest.main()
