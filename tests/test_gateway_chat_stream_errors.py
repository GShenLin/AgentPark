import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.cli_provider_runtime.chat_wire import responses_sse_to_chat
from src.cli_provider_runtime.http_transport import UpstreamHttpError
from src.providers.curl_transport import CurlHttpTransport
from src.public_gateway.access_log import PublicGatewayAccessLog
from src.public_gateway.routes import register_public_gateway_routes
from src.public_gateway.service import GatewayAuthorization, PublicGatewayService


@pytest.mark.parametrize("responses_api", [True, False])
def test_gateway_chat_preserves_stream_failure_and_logs_only_diagnostics(tmp_path, monkeypatch, responses_api):
    config = {"type": "openai", "model": "model", "responsesApi": responses_api, "apiKey": "test",
              "baseUrl": "https://provider.invalid/v1"}
    service = PublicGatewayService(str(tmp_path))
    service.authorize = lambda *_: GatewayAuthorization(True)
    service.store.resolve_model = lambda *_: ({"providerId": "test"}, config)
    error = {
        "message": "private provider message", "type": "service_unavailable_error",
        "code": "server_is_overloaded", "status_code": 503,
        "headers": {"Retry-After": "7", "Retry-After-Ms": "7000", "x-should-retry": "true",
                    "Authorization": "private bearer", "Set-Cookie": "private cookie",
                    "X-Request-ID": "req_upstream"},
    }
    calls = []

    def send(_transport, **kwargs):
        calls.append(kwargs["url"])
        if responses_api:
            yield json.dumps({"type": "response.created", "response": {"id": "resp_test"}})
            yield json.dumps({"type": "response.failed", "response": {"status": "failed", "error": error}})
        else:
            yield json.dumps({"choices": [{"delta": {"role": "assistant"}}]})
            yield json.dumps({"error": error})
        yield "[DONE]"

    monkeypatch.setattr(CurlHttpTransport, "stream_sse_data", send)
    app = FastAPI()
    register_public_gateway_routes(app, service)
    with TestClient(app) as client:
        result = client.post("/v1/chat/completions", json={
            "model": "model", "messages": [{"role": "user", "content": "hello"}], "stream": True,
        })
    assert result.status_code == 200
    assert calls == [config["baseUrl"] + ("/responses" if responses_api else "/chat/completions")]
    frames = [line[6:] for line in result.text.splitlines() if line.startswith("data: ")]
    assert len(frames) == 3
    assert json.loads(frames[0])["choices"][0]["delta"]["role"] == "assistant"
    assert json.loads(frames[1]) == {"error": {
        "message": error["message"], "type": error["type"], "code": error["code"], "status": 503,
        "request_id": "req_upstream",
        "headers": {"retry-after": "7", "retry-after-ms": "7000", "x-should-retry": "true"},
    }}
    assert frames[2] == "[DONE]"
    log = PublicGatewayAccessLog(str(tmp_path))
    entry, = log.recent_requests()
    assert entry["requestId"] == result.headers["x-request-id"]
    assert entry["event"] == "stream_failed" and entry["reason"] == "upstream_stream_error"
    assert entry["upstreamStreamError"] == {
        "eventType": "error", "errorType": error["type"], "code": error["code"],
        "upstreamRequestId": "req_upstream", "upstreamStatus": 503,
    }
    assert "private" not in (tmp_path / ".runtime/public-gateway-access.log").read_text(encoding="utf-8")
    assert not list((tmp_path / ".runtime/public-gateway-usage").glob("*.jsonl"))


@pytest.mark.parametrize(("frame", "expected"), [
    (b'event: error\ndata: {"code":"rate_limit_exceeded","message":"overloaded","status":429}\n\n',
     {"code": "rate_limit_exceeded", "message": "overloaded", "status": 429}),
    (b'data: {"type":"response.error","error":{"code":"insufficient_quota","message":"overloaded"}}\n\n',
     {"code": "insufficient_quota", "message": "overloaded"}),
    (b'data: {"type":"error","code":"server_is_overloaded","message":"busy","request_id":"req_42"}\n\n',
     {"code": "server_is_overloaded", "message": "busy", "request_id": "req_42"}),
    (b'data: {"error":{"message":"overloaded"},"status_code":"503","headers":{"retry-after":"1"}}\n\n',
     {"message": "overloaded", "status": 503, "headers": {"retry-after": "1"}}),
    (b'data: {"error":{"message":"Our servers are currently overloaded. Please try again later."}}\n\n',
     {"message": "Our servers are currently overloaded. Please try again later."}),
])
def test_chat_error_is_terminal_and_never_infers_status_from_message(frame, expected):
    frames = [frame, b'data: {"type":"response.completed","response":{}}\n\n', b"data: [DONE]\n\n"]
    error_frame, done = responses_sse_to_chat(frames, model="model")
    assert json.loads(error_frame[6:]) == {"error": {"type": "agentpark_gateway_error", **expected}}
    assert done == b"data: [DONE]\n\n"


@pytest.mark.parametrize("started", [True, False])
def test_http_503_keeps_its_status_before_and_after_stream_start(started):
    upstream = UpstreamHttpError(503, b"private raw response", {
        "Retry-After": "5", "Authorization": "secret", "X-Request-Id": "req_test",
    }, output_started=started)

    def chunks():
        if started:
            yield b'data: {"type":"response.created","response":{"id":"resp_1"}}\n\n'
        raise upstream

    stream = responses_sse_to_chat(chunks(), model="model")
    if not started:
        with pytest.raises(UpstreamHttpError) as caught:
            next(stream)
        assert caught.value is upstream
        return
    _, error_frame, done = stream
    assert json.loads(error_frame[6:]) == {"error": {
        "type": "agentpark_gateway_error", "status": 503, "request_id": "req_test",
        "headers": {"retry-after": "5"}, "message": "Upstream HTTP 503",
    }}
    assert done == b"data: [DONE]\n\n"
