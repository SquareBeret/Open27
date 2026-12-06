# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
#
# Copyright (c) 2026 Square Beret

"""Contract and wire-level regression checks for the optional maintenance adapter."""
import asyncio
import json
import tempfile
from pathlib import Path

import pytest

from open27.provider.response_adapter import AdapterSession, adapt, contract, MAX_BYTES
from open27.provider.relay import HTTPTrace, RelayManager
from open27.host.monitor import Monitor


def request_payload(stream=False):
    return {"model": "qwen3:14b", "stream": stream, "messages": [{"role": "user", "content": "Nothing new"}],
            "tool_choice": "required", "parallel_tool_calls": False,
            "tools": [{"type": "function", "function": {"name": "context_apply_memory_actions", "parameters": {
                "type": "object", "additionalProperties": False, "required": ["creates", "updates", "deletes"],
                "properties": {key: {"type": "array", "items": {"type": "object", "additionalProperties": False,
                               "required": ["fact"], "properties": {"fact": {"type": "string"}}}}
                               for key in ("creates", "updates", "deletes")}}}}]}


def completion(content="[]"):
    return {"id": "example", "object": "chat.completion", "model": "qwen3:14b", "choices": [
        {"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop"}]}


def wire_request(payload):
    body = json.dumps(payload).encode()
    return b"POST /v1/chat/completions HTTP/1.1\r\nHost: local\r\nContent-Type: application/json\r\nContent-Length: " + str(len(body)).encode() + b"\r\n\r\n" + body


def wire_response(body, sse=False, chunked=False):
    mime = b"text/event-stream" if sse else b"application/json"
    headers = b"HTTP/1.1 200 OK\r\nContent-Type: " + mime + b"\r\n"
    if chunked:
        return headers + b"Transfer-Encoding: chunked\r\n\r\n" + hex(len(body))[2:].encode() + b"\r\n" + body + b"\r\n0\r\n\r\n"
    return headers + b"Content-Length: " + str(len(body)).encode() + b"\r\n\r\n" + body


def session(enabled=None, records=None, content=None):
    records = records if records is not None else []
    return AdapterSession(enabled or (lambda: 1), lambda f, p=None: records.append((f, p)),
                          content or (lambda: (True, 1)), HTTPTrace.assemble_sse)


@pytest.mark.parametrize("content,reason", [("[]", "empty_memory_actions"),
    ('{"creates":[],"updates":[],"deletes":[]}', "json_arguments")])
def test_only_schema_valid_arguments_are_wrapped(content, reason):
    original = completion(content)
    replacement, result = adapt(original, contract(request_payload()))
    assert result == reason
    assert original["choices"][0]["message"]["content"] == content
    choice = replacement["choices"][0]
    assert choice["finish_reason"] == "tool_calls"
    assert json.loads(choice["message"]["tool_calls"][0]["function"]["arguments"]) == {
        "creates": [], "updates": [], "deletes": []}


@pytest.mark.parametrize("content", ["No updates needed", "{}", '{"creates":[],"updates":[],"deletes":[],"extra":1}',
    '{"creates":[{"fact":1}],"updates":[],"deletes":[]}', '{"creates":[],"creates":[],"updates":[],"deletes":[]}'])
def test_ambiguous_or_invalid_output_is_not_repaired(content):
    assert adapt(completion(content), contract(request_payload()))[0] is None


def test_request_contract_excludes_actions_and_optional_tools():
    payload = request_payload()
    payload["tools"][0]["function"]["name"] = "accessory_set_face_tracking"
    assert contract(payload) is None


def test_valid_tool_calls_and_dialogue_updates_are_not_guessed():
    selected = contract(request_payload())
    payload, _ = adapt(completion(), selected)
    assert adapt(payload, selected) == (None, "valid")
    payload["choices"][0]["message"]["tool_calls"][0]["function"]["arguments"] = "{}"
    assert adapt(payload, selected) == (None, "schema_mismatch")
    request = request_payload()
    request["tools"][0]["function"] = {"name": "context_apply_background_update", "parameters": {
        "type": "object", "additionalProperties": False, "required": ["dialogue_state", "rolling_summary"],
        "properties": {key: {"type": "object", "additionalProperties": False, "properties": {}}
                       for key in ("dialogue_state", "rolling_summary")}}}
    selected = contract(request)
    assert adapt(completion(), selected)[0] is None
    assert adapt(completion('{"dialogue_state":{},"rolling_summary":{}}'), selected)[0] is not None
    payload = request_payload()
    payload["tool_choice"] = "auto"
    assert contract(payload) is None
    payload = request_payload()
    payload["tools"].append(payload["tools"][0])
    assert contract(payload) is None


@pytest.mark.parametrize("chunked", [False, True])
def test_fragmented_headers_and_keepalive_preserve_or_repair_exact_messages(chunked):
    records = []
    adapter = session(records=records)
    request = wire_request(request_payload())
    for i in range(0, len(request), 3):
        adapter.request(request[i:i+3])
    response = wire_response(json.dumps(completion()).encode(), chunked=chunked)
    result = b"".join(adapter.response(response[i:i+7]) for i in range(0, len(response), 7))
    head, body = result.split(b"\r\n\r\n", 1)
    assert b"transfer-encoding" not in head.lower()
    assert json.loads(body)["choices"][0]["finish_reason"] == "tool_calls"
    assert records[-1][0]["status"] == "empty_memory_actions"
    assert records[-1][1]["original"]["choices"][0]["message"]["content"] == "[]"
    assert records[-1][1]["adapted"]["choices"][0]["finish_reason"] == "tool_calls"
    adapter.request(request)
    unchanged = wire_response(json.dumps(completion("No updates needed")).encode(), chunked=chunked)
    assert b"".join(adapter.response(unchanged[i:i+5]) for i in range(0, len(unchanged), 5)) == unchanged


def test_sse_repair_and_incomplete_stream_pass_through():
    adapter = session()
    adapter.request(wire_request(request_payload(stream=True)))
    events = [{"model": "qwen3:14b", "choices": [{"index": 0, "delta": {"role": "assistant", "content": "["}}]},
              {"choices": [{"index": 0, "delta": {"content": "]"}, "finish_reason": "stop"}]}]
    body = ("".join("data: " + json.dumps(e) + "\n\n" for e in events) + "data: [DONE]\n\n").encode()
    response = wire_response(body, sse=True, chunked=True)
    result = b"".join(adapter.response(response[i:i+11]) for i in range(0, len(response), 11))
    assert b'"finish_reason": "tool_calls"' in result and result.endswith(b"data: [DONE]\n\n")
    adapter.request(wire_request(request_payload(stream=True)))
    incomplete = wire_response(body.replace(b"data: [DONE]\n\n", b""), sse=True)
    assert adapter.response(incomplete) == incomplete


def test_opt_out_and_midflight_disable_are_transparent():
    enabled = [0]
    adapter = session(enabled=lambda: enabled[0])
    adapter.request(wire_request(request_payload()))
    response = wire_response(json.dumps(completion()).encode())
    assert adapter.response(response) == response
    enabled[0] = 1
    adapter.request(wire_request(request_payload()))
    assert adapter.response(response[:-5]) == b""
    enabled[0] = 0
    assert adapter.response(response[-5:]) == response


def test_limits_timeout_unknown_schema_and_audit_consent():
    adapter = session()
    adapter.request(wire_request(request_payload()))
    response = wire_response(json.dumps(completion("x" * MAX_BYTES)).encode())
    assert adapter.response(response) == response
    adapter = session()
    adapter.request(wire_request(request_payload()))
    prefix = wire_response(json.dumps(completion()).encode())[:-5]
    assert adapter.response(prefix) == b""
    assert adapter.abandon("timeout") == prefix
    assert adapter.response(b"tail") == b"tail"
    payload = request_payload()
    payload["tools"][0]["function"]["parameters"]["oneOf"] = []
    assert adapt(completion(), contract(payload))[0] is None
    consent = [(True, 1)]
    records = []
    adapter = session(records=records, content=lambda: consent[0])
    adapter.request(wire_request(request_payload()))
    response = wire_response(json.dumps(completion()).encode())
    adapter.response(response[:-5])
    consent[0] = (False, 2)
    adapter.response(response[-5:])
    assert records[-1][1] is None


def test_unsupported_compression_and_conversation_stream_are_exact():
    adapter = session()
    adapter.request(wire_request(request_payload()))
    response = wire_response(b"not a gzip decoder").replace(b"Content-Type:", b"Content-Encoding: gzip\r\nContent-Type:")
    assert adapter.response(response) == response
    payload = request_payload(stream=True)
    payload["tools"][0]["function"]["name"] = "accessory_set_face_tracking"
    adapter.request(wire_request(payload))
    response = wire_response(b"data: something\n\n", sse=True, chunked=True)
    first = response.index(b"\r\n\r\n") + 4
    assert adapter.response(response[:first]) == response[:first]
    assert adapter.response(response[first:]) == response[first:]


def test_repair_switch_is_authenticated_and_kept_across_restarts():
    from starlette.testclient import TestClient
    from open27.host.server import create_app
    from test_host import Rig
    rig = Rig()
    try:
        with TestClient(create_app(rig.service())) as http:
            assert http.put("/v1/comms", json={"repair": True}).status_code == 401
            headers = {"Authorization": "Bearer " + rig.settings.token}
            assert http.put("/v1/comms", headers=headers, json={"repair": "yes"}).status_code == 400
            result = http.put("/v1/comms", headers=headers, json={"repair": True}).json()
            assert result["repair"] is True and result["content"] is False
            assert http.get("/v1/comms", headers=headers).json()["repair"] is True
        with TestClient(create_app(rig.service())) as http:  # Open27 restarted
            body = http.get("/v1/comms", headers=headers).json()
            assert body["repair"] is True and body["content"] is False, "repair kept, content consent still resets"
            http.put("/v1/comms", headers=headers, json={"repair": False})
        with TestClient(create_app(rig.service())) as http:
            assert http.get("/v1/comms", headers=headers).json()["repair"] is False
    finally:
        rig.close()


def test_audit_redaction_storage_and_restart():
    with tempfile.TemporaryDirectory() as tmp:
        monitor = Monitor(Path(tmp) / "comms.json")
        monitor.configure(repair=True, content=True)
        monitor.secrets.add("private-secret")
        adapter = AdapterSession(lambda: monitor.repair_generation if monitor.repair else 0,
                                 monitor.record, lambda: (monitor.content, monitor.generation), HTTPTrace.assemble_sse)
        adapter.request(wire_request(request_payload()))
        payload = completion('{"creates":[{"fact":"private-secret"}],"updates":[],"deletes":[]}')
        adapter.response(wire_response(json.dumps(payload).encode()))
        entry = monitor.snapshot()["entries"][0]
        assert entry["kind"] == "adapter" and entry["tool"] == "context_apply_memory_actions"
        assert "private-secret" not in json.dumps(entry)
        assert entry["preview"]["original"] and entry["preview"]["adapted"]
        monitor.close()
        again = Monitor(monitor.path)
        assert not again.repair
        again.close()


def test_real_relay_repairs_once_without_replaying_request():
    async def run():
        requests = []
        async def upstream(reader, writer):
            head = await reader.readuntil(b"\r\n\r\n")
            size = int(next(line.split(b":", 1)[1] for line in head.split(b"\r\n") if line.lower().startswith(b"content-length:")))
            requests.append(await reader.readexactly(size))
            writer.write(wire_response(json.dumps(completion()).encode()))
            await writer.drain()
            writer.close()
        server = await asyncio.start_server(upstream, "127.0.0.1", 0)
        manager = RelayManager()
        try:
            relay = await manager.ensure("test", listen_host="127.0.0.1", target_host="127.0.0.1",
                                         target_port=server.sockets[0].getsockname()[1], allow={"127.0.0.1"})
            relay.adapter_enabled = lambda: 1
            reader, writer = await asyncio.open_connection("127.0.0.1", relay.listen_port)
            writer.write(wire_request(request_payload()))
            await writer.drain()
            result = await asyncio.wait_for(reader.read(), 3)
            assert json.loads(result.split(b"\r\n\r\n", 1)[1])["choices"][0]["finish_reason"] == "tool_calls"
            assert len(requests) == 1
            writer.close()
            await writer.wait_closed()
        finally:
            await manager.close_all()
            server.close()
            await server.wait_closed()
    asyncio.run(run())


def _tool_reply(arguments):
    return {"id": "example", "object": "chat.completion", "model": "qwen3:14b", "choices": [
        {"index": 0, "finish_reason": "tool_calls", "message": {"role": "assistant", "content": None, "tool_calls": [
            {"id": "call_1", "type": "function", "function": {"name": "context_apply_memory_actions",
                                                               "arguments": arguments}}]}}]}


@pytest.mark.parametrize("arguments", ['{"creates":[{"fact":"Likes tea"}]}',
    '{"creates":[],"updates":null,"deletes":null}', '{"deletes":[]}'])
def test_missing_or_null_memory_lists_become_empty(arguments):
    original = _tool_reply(arguments)
    replacement, reason = adapt(original, contract(request_payload()))
    assert reason == "missing_fields_filled"
    assert original["choices"][0]["message"]["tool_calls"][0]["function"]["arguments"] == arguments
    call = replacement["choices"][0]["message"]["tool_calls"][0]
    assert call["id"] == "call_1"
    args = json.loads(call["function"]["arguments"])
    present = {k: v for k, v in json.loads(arguments).items() if v is not None}
    assert args == {"creates": [], "updates": [], "deletes": [], **present}


@pytest.mark.parametrize("arguments", ['{}', '{"creates":[{"fact":1}]}', '{"creates":[],"extra":1}',
    '{"creates":null,"updates":null,"deletes":null}', '{"creates":"none"}'])
def test_missing_field_repair_never_guesses(arguments):
    assert adapt(_tool_reply(arguments), contract(request_payload())) == (None, "schema_mismatch")


def test_missing_fields_in_text_reply_are_filled_and_wrapped():
    replacement, reason = adapt(completion('{"creates":[{"fact":"Likes tea"}]}'), contract(request_payload()))
    assert reason == "missing_fields_filled"
    assert json.loads(replacement["choices"][0]["message"]["tool_calls"][0]["function"]["arguments"]) == {
        "creates": [{"fact": "Likes tea"}], "updates": [], "deletes": []}


def test_sse_tool_call_with_missing_lists_is_repaired_on_the_wire():
    records = []
    s = session(records=records)
    s.request(wire_request(request_payload(stream=True)))
    events = [{"id": "x", "object": "chat.completion.chunk", "choices": [{"index": 0, "delta": {
        "role": "assistant", "tool_calls": [{"index": 0, "id": "call_1", "type": "function", "function": {
            "name": "context_apply_memory_actions", "arguments": '{"creates":[]}'}}]}, "finish_reason": None}]},
        {"id": "x", "object": "chat.completion.chunk", "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]}]
    body = "".join("data: " + json.dumps(e) + "\n\n" for e in events).encode() + b"data: [DONE]\n\n"
    out = s.response(wire_response(body, sse=True))
    assert records[-1][0]["status"] == "missing_fields_filled"
    data = json.loads(out.split(b"\r\n\r\n", 1)[1].split(b"\n\n")[0][6:])
    args = json.loads(data["choices"][0]["delta"]["tool_calls"][0]["function"]["arguments"])
    assert args == {"creates": [], "updates": [], "deletes": []}
