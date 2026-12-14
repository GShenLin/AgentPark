"""Gateway errors remain actionable by native Harness retry policies."""
import json
import urllib.error
import urllib.request

import pytest

from nodes.claude_node.runtime.provider_gateway import ClaudeProviderGateway
from src.cli_provider_runtime import http_transport
from src.cli_provider_runtime.gateway_dispatch import dispatch_responses
from src.cli_provider_runtime.http_transport import UpstreamHttpError
from src.harness.responses_gateway import HarnessResponsesGateway
from src.provider_auth.credentials import ProviderRequestCredentials
from src.providers.curl_transport import CurlResponse, CurlTransportError


TLS_ERROR = "curl: (35) schannel: failed to receive handshake, SSL/TLS connection failed"
UPSTREAM_BODY = b'{"error":{"message":"provider unavailable","type":"upstream_error"}}'


@pytest.fixture(params=["responses", "chat", "messages"])
def endpoint(request, monkeypatch):
    config = {"type": "openai", "model": "test", "supportmode": ["chat"],
              "apiKey": "stub", "baseUrl": "https://provider.invalid/v1",
              "maxRetries": 7, "retryDelaySec": 0}
    monkeypatch.setattr("src.config_loader.ConfigLoader.get_provider_config", lambda self, key: dict(config))
    gateway = ClaudeProviderGateway() if request.param == "messages" else HarnessResponsesGateway()
    lease = gateway.register("p")
    suffix = {"responses": "/responses", "chat": "/chat/completions", "messages": "/v1/messages"}[request.param]
    try:
        yield lease.base_url + suffix, config, request.param
    finally:
        gateway.release(lease.token)
        gateway.close()


def _request(url, *, stream):
    payload = {"model": "test", "input": "hello", "messages": [{"role": "user", "content": "hello"}],
               "max_tokens": 64, "stream": stream}
    return urllib.request.Request(url, data=json.dumps(payload).encode(), headers={"Content-Type": "application/json"})


@pytest.mark.parametrize("provider", ["responses", "openai", "claude", "gemini"])
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("failure", ["tls", 400, 429, 503])
def test_failure_reaches_harness_without_hidden_retries(endpoint, monkeypatch, provider, stream, failure):
    url, config, _ = endpoint
    config.update(type="openai" if provider == "responses" else provider, responsesApi=provider == "responses")

    class Transport:
        attempts = 0

        def post_json_response(self, **kwargs):
            self.attempts += 1
            if failure == "tls":
                raise CurlTransportError(TLS_ERROR)
            return CurlResponse(status_code=failure, body=UPSTREAM_BODY.decode(),
                                headers={"content-type": "application/json", "Retry-After": "13",
                                         "retry-after-ms": "13000", "x-should-retry": "true"})

        def stream_sse_data(self, **kwargs):
            yield self.post_json_response(**kwargs)

    transport = Transport()
    monkeypatch.setattr(http_transport, "_CURL", transport)
    # A failed request must leave the same lease usable for the Harness's next decision.
    for attempt in (1, 2):
        with pytest.raises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(_request(url, stream=stream), timeout=5)
        with caught.value as response:
            assert response.code == (502 if failure == "tls" else failure)
            body = response.read()
            if failure == "tls":
                assert TLS_ERROR in json.loads(body)["error"]["message"]
            else:
                assert body == UPSTREAM_BODY
                assert response.headers["Retry-After"] == "13"
                assert response.headers["retry-after-ms"] == "13000"
                assert response.headers["x-should-retry"] == "true"
        assert transport.attempts == attempt


def test_stream_failure_is_reported_without_replaying_partial_output(endpoint, monkeypatch):
    url, _, protocol = endpoint
    calls = []

    class Transport:
        def stream_sse_data(self, **kwargs):
            calls.append(kwargs)
            yield json.dumps({"id": "chat-one", "choices": [{"index": 0, "delta": {"content": "PARTIAL"}}]})
            raise CurlTransportError(TLS_ERROR)

    monkeypatch.setattr(http_transport, "_CURL", Transport())
    with urllib.request.urlopen(_request(url, stream=True), timeout=5) as response:
        assert response.status == 200
        wire = response.read().decode()
    assert "PARTIAL" in wire and TLS_ERROR in wire
    assert len(calls) == 1
    events = [json.loads(line[6:]) for line in wire.splitlines() if line.startswith("data: ")]
    error = events[-1]
    if protocol == "responses":
        assert error["type"] == "response.failed"
        assert error["response"]["error"]["code"] == "server_error"
    else:
        assert error["error"]["type"] == ("api_error" if protocol == "messages" else "server_error")
    assert "response.completed" not in wire and "message_stop" not in wire


def test_oauth_rejection_is_not_replayed_inside_conversation_gateway(monkeypatch):
    resolutions, attempts = [], []

    def credentials(config, *, force_refresh=False):
        resolutions.append(force_refresh)
        return ProviderRequestCredentials("https://provider.invalid", {"Authorization": "Bearer stub"})

    def reject(**kwargs):
        attempts.append(kwargs)
        raise UpstreamHttpError(401, b'{"error":"expired"}')

    monkeypatch.setattr("src.cli_provider_runtime.gateway_dispatch.resolve_provider_request_credentials", credentials)
    monkeypatch.setattr("src.cli_provider_runtime.gateway_dispatch.open_json_request", reject)
    with pytest.raises(UpstreamHttpError) as caught:
        dispatch_responses({"type": "openai", "responsesApi": True, "authMode": "codex", "model": "test"},
                           {"input": "hello", "stream": True})
    assert caught.value.status == 401
    assert resolutions == [False] and len(attempts) == 1
