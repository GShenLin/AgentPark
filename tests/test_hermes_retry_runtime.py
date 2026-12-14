"""The real Hermes runtime owns recovery across failed gateway requests; no paid API calls."""
import json
import os
import threading

import pytest

from src.cli_provider_runtime import http_transport
from src.harness.contracts import HarnessContext
from src.harness.registry import create_adapter
from src.harness.responses_gateway import HarnessResponsesGateway
from src.providers.curl_transport import CurlResponse, CurlTransportError


@pytest.mark.skipif(not os.environ.get("AGENTPARK_TEST_HERMES_PYTHON"), reason="Set Hermes environment Python")
@pytest.mark.parametrize("failure", ["tls", "rate_limit", "stream_drop"])
def test_native_hermes_retries_and_completes_same_turn(tmp_path, monkeypatch, failure):
    attempts = []
    observations = []

    class Transport:
        def stream_sse_data(self, **kwargs):
            attempts.append(kwargs)
            if len(attempts) == 1:
                if failure == "rate_limit":
                    yield CurlResponse(status_code=429, body='{"error":{"message":"slow down","type":"rate_limit_error"}}',
                                       headers={"content-type": "application/json", "retry-after": "0.01"})
                    return
                if failure == "stream_drop":
                    yield json.dumps({"id": "chat-stub", "choices": [{"index": 0, "delta": {"role": "assistant"}}]})
                raise CurlTransportError("curl: (35) schannel: failed to receive handshake, SSL/TLS connection failed")
            yield json.dumps({"id": "chat-stub", "choices": [{"index": 0, "delta": {"content": "HARNESS_RECOVERED"}}]})
            yield json.dumps({"id": "chat-stub", "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                              "usage": {"prompt_tokens": 20, "completion_tokens": 5, "total_tokens": 25}})
            yield "[DONE]"
            yield CurlResponse(status_code=200, body="")

    monkeypatch.setattr(http_transport, "_CURL", Transport())
    config = {"type": "openai", "model": "test", "supportmode": ["chat"], "apiKey": "stub",
              "baseUrl": "https://provider.invalid/v1", "maxRetries": 9, "retryDelaySec": 0}
    monkeypatch.setattr("src.config_loader.ConfigLoader.get_provider_config", lambda self, key: dict(config))
    monkeypatch.setattr("src.harness.adapters.resident.command_argv",
                        lambda key: [os.environ["AGENTPARK_TEST_HERMES_PYTHON"]])
    gateway = HarnessResponsesGateway()
    monkeypatch.setattr(HarnessResponsesGateway, "_instance", gateway)
    node = tmp_path / "node"
    node.mkdir()
    cancellation = threading.Event()
    context = HarnessContext(str(node / "config.json"), str(node),
                             {"provider_id": "p", "working_path": str(tmp_path), "cancel_event": cancellation})
    adapter = create_adapter("hermes_agent")
    timer = threading.Timer(90, cancellation.set)
    timer.start()
    try:
        adapter.prepare(context)
        with gateway.observe_requests(adapter.lease.token, observations.append):
            result = adapter.run("Reply HARNESS_RECOVERED.", context)
        assert result.text == "HARNESS_RECOVERED"
        assert len(attempts) == len(observations) == 2
        assert [event["params"]["request_index"] for event in observations] == [1, 2]
        assert adapter.is_alive()
    finally:
        timer.cancel()
        adapter.close()
        gateway.close()
