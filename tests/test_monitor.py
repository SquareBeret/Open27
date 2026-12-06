# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
#
# Copyright (c) 2026 Square Beret

"""CR15: privacy boundaries, failure semantics and passive relay observation."""
import asyncio
import json
import tempfile
import time
import threading
from unittest.mock import patch
from pathlib import Path

import httpx
from starlette.testclient import TestClient

from open27.host.monitor import Monitor, LIMIT
from open27.host.server import create_app
from open27.provider.relay import Relay, RelayTrace, RelayManager
from open27.transport.client import DeviceClient
from open27.transport.errors import RequestTimeout
from open27.transport.events import EventStream
from test_host import Rig


def test_content_consent_secrets_retention_and_restart():
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "comms.json"
        m = Monitor(path)
        m.secrets.add("private-secret-value")
        payload = {"text": "private-secret-value Bearer abc123 http://user:pass@local/path?token=hidden",
                   "authorization": "hidden", "audio_base64": "hidden", "api_key": "hidden",
                   "tool_calls": [{"function": {"name": "update_context", "arguments": json.dumps({"rolling_summary": {"summary": "hello"}, "api_key": "hidden"})}}]}
        m.record({"kind": "http", "phase": "send", "headers": {"authorization": "hidden"}}, payload)
        assert "preview" not in m.snapshot()["entries"][0]
        m.configure(content=True)
        m.record({"kind": "relay", "phase": "receive"}, payload)
        record = m.snapshot()["entries"][0]
        encoded = json.dumps(record)
        assert "private-secret-value" not in encoded and "abc123" not in encoded and "hidden" not in encoded
        assert "user:pass" not in encoded and "rolling_summary" in encoded
        m.configure(content=False)
        m.record({"kind": "event"}, payload)
        assert "preview" not in m.snapshot()["entries"][0]
        for i in range(LIMIT + 10):
            m.record({"kind": "event", "attempt": i})
        assert len(m.snapshot()["entries"]) == LIMIT
        m.close()
        again = Monitor(path)
        assert not again.content
        assert len(again.entries) == LIMIT
        again.clear()
        again.close()
        assert not any("preview" in e for e in json.loads(path.read_text()))


def test_broken_storage_does_not_interrupt_collection():
    with tempfile.TemporaryDirectory() as tmp:
        bad = Path(tmp) / "not-a-folder"
        bad.write_text("x")
        m = Monitor(bad / "comms.json")
        m.record({"kind": "event"})
        m.close()
        assert m.storage_errors > 0
        assert m.snapshot()["entries"]


def test_slow_disk_does_not_block_records_and_clear_cannot_restore_stale_history():
    with tempfile.TemporaryDirectory() as tmp:
        entered, release = threading.Event(), threading.Event()
        original = Path.write_text
        def slow_write(path, *args, **kwargs):
            if path.suffix == ".tmp":
                entered.set()
                release.wait(2)
            return original(path, *args, **kwargs)
        with patch.object(Path, "write_text", slow_write):
            m = Monitor(Path(tmp) / "comms.json")
            assert entered.wait(1)
            started = time.monotonic()
            for i in range(30):
                m.record({"kind": "event", "attempt": i})
            m.clear()
            assert time.monotonic() - started < .25
            release.set()
            m.close()
            assert all(e.get("kind") == "lifecycle" for e in json.loads(m.path.read_text()))


def test_device_events_have_no_invented_correlation_and_viewers_do_not_duplicate():
    client = DeviceClient("codie.test")
    records = []
    client.observer = lambda e, p=None: records.append((e, p))
    stream = EventStream(client, ["chat_turn"])
    event = stream._to_event({"type": "chat_turn", "data": {"text": "hello", "turn_id": "native-turn"}})
    assert event.correlation_id is None
    assert records[0][0]["origin"] == "CODIE"
    assert "correlation_id" not in records[0][0]
    viewer = EventStream(client, ["chat_turn"], monitor_events=False)
    viewer._to_event({"type": "chat_turn", "data": {"text": "hello"}})
    assert len(records) == 1
    asyncio.run(client.aclose())


def test_live_subscription_is_authenticated_and_reports_generations():
    rig = Rig()
    try:
        with TestClient(create_app(rig.service())) as http:
            with http.websocket_connect("/v1/comms/events?token=" + rig.settings.token) as ws:
                snapshot = ws.receive_json()
                assert snapshot["coverage"] and not snapshot["content"]
                assert snapshot["generation"]
            try:
                with http.websocket_connect("/v1/comms/events?token=wrong"):
                    raise AssertionError("unauthenticated socket accepted")
            except Exception as exc:
                assert getattr(exc, "code", None) == 4401
    finally:
        rig.close()


def test_sse_tool_arguments_are_reassembled():
    from open27.provider.relay import HTTPTrace
    result = HTTPTrace.assemble_sse([
        {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"name": "update_context", "arguments": '{"rolling_' }}]}}]},
        {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": 'summary":{}}'}}]}, "finish_reason": "tool_calls"}]}])
    tool = result["choices"][0]["message"]["tool_calls"][0]
    assert tool["function"]["name"] == "update_context"
    assert json.loads(tool["function"]["arguments"]) == {"rolling_summary": {}}


def test_device_retries_are_distinct_and_writes_remain_unknown_without_replay():
    async def run():
        calls = []
        async def unavailable(request):
            calls.append(request)
            raise httpx.ReadTimeout("secret exception text")
        client = DeviceClient("codie.test", transport=httpx.MockTransport(unavailable))
        records = []
        client.observer = lambda e, payload=None: records.append(e)
        try:
            await client.get("/auth/ping", signed=False, correlation_id="read-1")
        except RequestTimeout:
            pass
        assert len(calls) == 2
        assert [e["attempt"] for e in records if e["phase"] == "send"] == [1, 2]
        try:
            await client.post("/chat/turns", signed=False, correlation_id="write-1")
        except RequestTimeout:
            pass
        assert len(calls) == 3
        assert records[-1]["status"] == "unknown"
        assert "secret exception text" not in json.dumps(records)
        client.observer = lambda *args: (_ for _ in ()).throw(RuntimeError())
        try:
            await client.get("/auth/ping", signed=False)
        except RequestTimeout:
            pass
        await client.aclose()
    asyncio.run(run())


def test_protected_history_filters_clear_and_correlated_host_command():
    rig = Rig()
    svc = rig.service()
    try:
        with TestClient(create_app(svc)) as http:
            auth = {"Authorization": "Bearer " + rig.settings.token}
            for method in (http.get, http.put, http.delete):
                assert method("/v1/comms").status_code == 401
            assert http.put("/v1/comms", headers=auth, json={"content": "yes"}).status_code == 400
            pairing = http.post("/v1/pairing", headers=auth, json={"host": "codie-a.test", "port": 8081}).json()
            http.post("/v1/pairing/" + pairing["pairing_id"] + "/confirm", headers=auth,
                      json={"code": rig.devices["codie-a.test"].displayed_code})
            response = http.post("/v1/devices/dev-a/commands", headers=auth,
                                 json={"command": "conversation.state", "correlation_id": "test-trace"})
            assert response.status_code == 200
            history = http.get("/v1/comms?device_id=dev-a", headers=auth).json()
            matching = [e for e in history["entries"] if e.get("correlation_id") == "test-trace"]
            assert {e["kind"] for e in matching} == {"command", "http"}
            assert not any("preview" in e for e in matching)
            assert http.get("/v1/comms?kind=command", headers=auth).json()["entries"]
            assert http.get("/v1/comms?kind=relay", headers=auth).json()["entries"] == []
            generation = history["generation"]
            cleared = http.delete("/v1/comms", headers=auth).json()
            assert not cleared["entries"] and cleared["generation"] != generation
    finally:
        rig.close()


def test_passive_http_json_sse_keepalive_and_midstream_consent():
    relay = Relay("ollama", "127.0.0.1", 11435, "127.0.0.1", 11434, {"127.0.0.1"})
    records = []
    consent = [True, 1]
    relay.observer = lambda e, p=None: records.append((e, p))
    relay.capture_content = lambda: tuple(consent)
    trace = RelayTrace(relay, "192.168.1.2")
    request = json.dumps({"model": "CodieAnswers", "tool_choice": "required", "parallel_tool_calls": False,
                          "tools": [{"type": "function", "function": {"name": "update_context"}}]}).encode()
    wire = b"POST /v1/chat/completions?token=hidden HTTP/1.1\r\nHost: local\r\nAuthorization: Bearer hidden\r\nContent-Type: application/json\r\nContent-Length: " + str(len(request)).encode() + b"\r\n\r\n" + request
    for i in range(0, len(wire), 7):
        trace.request.feed(wire[i:i+7])
    assert records[-1][1]["model"] == "CodieAnswers"
    assert "hidden" not in json.dumps(records)
    op = records[-1][0]["operation_id"]
    body = b'data: {"choices":[{"delta":{"content":"hello"}}]}\n\ndata: [DONE]\n\n'
    trace.response.feed(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nTransfer-Encoding: chunked\r\n\r\n")
    chunked = hex(len(body))[2:].encode() + b"\r\n" + body + b"\r\n0\r\n\r\n"
    for i in range(0, len(chunked), 3):
        trace.response.feed(chunked[i:i+3])
    assert records[-1][0]["operation_id"] == op
    assert records[-1][1]["choices"][0]["message"]["content"] == "hello"
    trace.request.feed(wire)
    trace.response.feed(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 16\r\n\r\n")
    trace.response.feed(b'{"text":')
    consent[:] = [False, 2]
    trace.response.feed(b'"hello"}')
    assert records[-1][1] is None
    assert not trace.request.disabled and not trace.response.disabled


def test_relay_forwarding_survives_unparseable_traffic_and_observer_failure():
    async def run():
        async def echo(reader, writer):
            while chunk := await reader.read(100):
                writer.write(chunk)
                await writer.drain()
            writer.close()
        server = await asyncio.start_server(echo, "127.0.0.1", 0)
        manager = RelayManager()
        try:
            port = server.sockets[0].getsockname()[1]
            relay = await manager.ensure("x", listen_host="127.0.0.1", target_host="127.0.0.1", target_port=port, allow={"127.0.0.1"})
            relay.observer = lambda *args: (_ for _ in ()).throw(RuntimeError("observer broke"))
            relay.capture_content = lambda: (True, 1)
            reader, writer = await asyncio.open_connection("127.0.0.1", relay.listen_port)
            for data in (b"not http\r\n\r\n", b"still forwards"):
                writer.write(data)
                await writer.drain()
                assert await asyncio.wait_for(reader.readexactly(len(data)), 2) == data
            writer.close()
            await writer.wait_closed()
        finally:
            await manager.close_all()
            server.close()
            await server.wait_closed()
    asyncio.run(run())


def test_large_stream_preserves_completion_ending_in_monitor():
    relay = Relay("ollama", "127.0.0.1", 11435, "127.0.0.1", 11434, {"127.0.0.1"})
    records = []
    relay.observer = lambda e, p=None: records.append((e, p))
    relay.capture_content = lambda: (True, 1)
    trace = RelayTrace(relay, "192.168.1.2")
    trace.request.feed(b"POST /v1/chat/completions HTTP/1.1\r\nHost: local\r\nContent-Length: 2\r\n\r\n{}")
    events = [{"model": "qwen3:14b", "choices": [{"delta": {"content": "x" * 1500}}]} for _ in range(110)]
    events.append({"choices": [{"delta": {}, "finish_reason": "stop"}]})
    body = ("".join("data: " + json.dumps(e) + "\n\n" for e in events) + "data: [DONE]\n\n").encode()
    assert len(body) > 128 * 1024
    trace.response.feed(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nContent-Length: " + str(len(body)).encode() + b"\r\n\r\n" + body)
    fields, payload = records[-1]
    assert not fields["truncated"]
    assert payload["choices"][0]["finish_reason"] == "stop"
    with tempfile.TemporaryDirectory() as tmp:
        m = Monitor(Path(tmp) / "comms.json")
        m.configure(content=True)
        payload["messages"] = [{"role": "user", "content": "x" * 1500} for _ in range(15)]
        m.record(fields, payload)
        entry = m.snapshot()["entries"][0]
        assert entry["preview_truncated"]
        assert entry["preview"]["model"] == "qwen3:14b"
        assert entry["preview"]["completion_summary"][0]["finish_reason"] == "stop"
        m.close()
