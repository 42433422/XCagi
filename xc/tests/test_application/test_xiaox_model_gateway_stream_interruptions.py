"""A lost Responses stream must preserve its original reservation and tool fence."""

import json
import time
from http.server import BaseHTTPRequestHandler

import anyio
import httpx
import pytest

from app.infrastructure.billing import model_usage as ledger
from tests.fixtures import xiaox_model_gateway as provider
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.fixtures.xiaox_model_gateway import gateway as gateway
from tests.fixtures.xiaox_model_gateway import post


@pytest.mark.parametrize("after_output", [False, True])
@pytest.mark.parametrize(
    "ending",
    ["eof", "premature_done", "read_error", "read_timeout", "event_timeout", "inference_deadline"],
)
def test_interrupted_stream_preserves_one_original_request(
    gateway, monkeypatch, after_output, ending
):
    client, store, calls, response, app = gateway
    event_timeout = "1" if ending == "inference_deadline" else "0.1"
    monkeypatch.setenv("XCAGI_MODEL_FIRST_EVENT_TIMEOUT_SEC", event_timeout)
    monkeypatch.setenv("XCAGI_MODEL_STREAM_IDLE_TIMEOUT_SEC", event_timeout)
    drained = []

    class Interrupted(httpx.AsyncByteStream):
        async def __aiter__(self):
            if after_output:
                yield provider.frame(
                    {"type": "response.created", "response": {**response, "status": "in_progress"}}
                )
                yield provider.frame(
                    {
                        "type": "response.output_item.added",
                        "item": provider.tool_call("held-call", "mcp__xcmax__request_input"),
                    }
                )
            if ending == "premature_done":
                yield b"data: [DONE]\n\n"
                drained.append(True)
            elif ending == "read_error":
                raise httpx.RemoteProtocolError("private transport detail")
            elif ending == "read_timeout":
                raise httpx.ReadTimeout("private transport detail")
            elif ending in {"event_timeout", "inference_deadline"}:
                for _ in range(25):
                    yield b": heartbeat\n\n"
                    await anyio.sleep(0.02)
                drained.append(True)

    headers = {"content-type": "text/event-stream"}
    provider.mock(app, calls, lambda _: httpx.Response(200, headers=headers, stream=Interrupted()))
    with monkeypatch.context() as lease:
        if ending == "inference_deadline":
            lease.setitem(store.binding.metadata, "deadline_at", time.time() + 0.25)
        result = post(client, stream=True)
    assert result.status_code == 200
    assert '"code": "model_stream_interrupted"' in result.text
    assert "private transport detail" not in result.text and "held-call" not in result.text
    assert not drained
    (row,) = store.binding.metadata["model_requests"].values()
    assert row["state"] == "unknown" and store.binding.metadata["model_reconciliation_required"]
    diagnostic = row["diagnostic"]
    root = store.binding.metadata["first_failure"]
    assert root["kind"] == "model_stream_interrupted" and root["stage"] == "model"
    assert root["phase"] == diagnostic["stream_phase"] and root["outcome"] == "unknown"
    assert "private" not in repr(root)
    assert diagnostic["failure_kind"] == "model_stream_interrupted"
    assert diagnostic["stream_end_reason"] == ending
    assert diagnostic["stream_phase"] == ("stream_idle" if after_output else "first_event")
    assert diagnostic["stream_frame"] == (2 if after_output else 0)
    assert diagnostic["output_started"] is after_output
    assert diagnostic["outcome"] == "unknown" and diagnostic["recovery_action"] == "reconcile"
    assert diagnostic["retryable"] is False
    if ending == "read_timeout":
        assert diagnostic["request_phase"] == "read"
    provider.assert_replay_blocked(gateway, stream=True)
    assert not store.run.llm_calls and ledger.get_model_wallet("71")["balance_units"] == 68


@pytest.mark.parametrize(
    "vendor,numbers,expected",
    [
        ("local", [None, None], [None, None]),
        ("local", [2**80, 2**80 + 1], [2**80, 2**80 + 1]),
        ("local", [None, 1], None),
        ("local", [0, True], None),
        ("xiaomi", [None, 37, None, 0], [None, 0, 1, 2]),
        ("xiaomi", [8, 8, 8, None], [0, 1, 2, 3]),
    ],
)
def test_sse_heartbeat_after_event_id_preserves_terminal_receipt(
    gateway, vendor, numbers, expected
):
    client, store, calls, response, app = gateway
    created = {"type": "response.created", "response": {**response, "status": "in_progress"}}
    completed = {"type": "response.completed", "response": response}
    provider.set_route(app, store, upstream_vendor=vendor)
    delta = {"type": "response.output_text.delta", "delta": "a"}
    events = [created, *[delta.copy() for _ in numbers[2:]], completed]
    for event, number in zip(events, numbers, strict=True):
        if number is not None:
            event["sequence_number"] = number

    def handler(request):
        content = b"id: upstream-1\n" + b": heartbeat\n\n".join(map(provider.frame, events))
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=content)

    provider.mock(app, calls, handler)
    result = post(client, stream=True)
    (row,) = store.binding.metadata["model_requests"].values()
    frames = [json.loads(line[6:]) for line in result.text.splitlines() if line]
    if expected is None:
        assert frames[-1]["error"]["code"] == "model_event_sequence_invalid"
        root = store.binding.metadata["first_failure"]
        assert root["kind"] == "model_event_sequence_invalid" and root["phase"] == "event_shape"
        assert row["state"] == "unknown" and not store.run.llm_calls
        provider.assert_replay_blocked(gateway, stream=True)
        return
    assert [e["type"] for e in frames] == [e["type"] for e in events]
    assert [e.get("sequence_number") for e in frames] == expected
    assert row["state"] == "completed"
    assert len(calls) == len(store.run.llm_calls) == 1
    assert ledger.get_model_wallet("71")["balance_units"] == 98


@pytest.mark.parametrize("stream,truncated_http_body", [(True, True), (True, False), (False, True)])
def test_real_socket_closes_during_model_response(gateway, stream, truncated_http_body):
    client, store, _, response, app = gateway
    paths = []
    content = (
        provider.frame({"type": "response.created", "response": {**response, "status": "in_progress"}})
        if stream
        else b'{"id":"resp_1",'
    )

    class Upstream(BaseHTTPRequestHandler):
        def do_POST(self):
            paths.append(self.path)
            self.rfile.read(int(self.headers["content-length"]))
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream" if stream else "application/json")
            if truncated_http_body:
                self.send_header("Content-Length", str(len(content) + 100))
            self.end_headers()
            self.wfile.write(content)

    with provider.loopback(app, store, Upstream):
        result = post(client, stream=stream)
        if stream:
            assert '"type": "response.created"' in result.text
            assert '"code": "model_stream_interrupted"' in result.text
        else:
            assert result.status_code == 502
        (row,) = store.binding.metadata["model_requests"].values()
        assert row["diagnostic"]["failure_kind"] == "model_stream_interrupted"
        assert row["diagnostic"]["stream_phase"] == (
            "stream_idle" if stream else "response_body"
        )
        assert row["diagnostic"]["stream_end_reason"] == (
            "read_error" if truncated_http_body else "eof"
        )
        assert row["diagnostic"]["recovery_action"] == "reconcile"
        assert row["state"] == "unknown"
        assert post(client, stream=stream).status_code == 409
        assert paths == ["/v1/responses"] and not store.run.llm_calls


def test_json_read_timeout_after_accepted_headers_records_original_failure(gateway):
    client, store, calls, _, app = gateway

    class TimeoutBody(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'{"id":'
            raise httpx.ReadTimeout("private transport detail")

    headers = {"content-type": "application/json"}
    provider.mock(app, calls, lambda _: httpx.Response(200, headers=headers, stream=TimeoutBody()))
    result = post(client)
    assert result.status_code == 502 and "private transport detail" not in result.text
    (row,) = store.binding.metadata["model_requests"].values()
    diagnostic = row["diagnostic"]
    assert diagnostic["failure_kind"] == "model_stream_interrupted"
    assert (
        diagnostic["stream_phase"] == "response_body" and diagnostic["error_type"] == "ReadTimeout"
    )
    assert diagnostic["stream_end_reason"] == "read_timeout" and diagnostic["retryable"] is False
    assert diagnostic["request_phase"] == "read"
    assert diagnostic["recovery_action"] == "reconcile" and row["state"] == "unknown"
    provider.assert_replay_blocked(gateway)
    assert not store.run.llm_calls and ledger.get_model_wallet("71")["balance_units"] == 68
