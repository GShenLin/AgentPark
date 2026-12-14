from __future__ import annotations

from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from types import SimpleNamespace

import pytest

from src.providers.curl_types import CurlTransportError
from src.providers.openai_agent import OpenAIAgent
from src.providers.openai_retry_policy import OpenAIRetryPolicy
from src.providers.openai_retry_policy import OpenAITransportTimeouts
from src.providers.openai_transport_errors import OpenAITransportError
from src.providers.openai_transport_errors import OpenAIHttpError
from src.providers.http_retry_advice import HttpRetryAdvice


def _agent(config):
    agent = OpenAIAgent.__new__(OpenAIAgent)
    agent.config = dict(config)
    agent.provider_name = "openai"
    agent.events = []
    agent.tool_event_callback = agent.events.append
    return agent


def _completed_response(text="ok"):
    return {
        "id": "resp-ok",
        "output": [
            {"type": "message", "content": [{"type": "output_text", "text": text}]}
        ],
    }


def test_retry_after_http_date_and_malformed_millisecond_hint():
    future = datetime.now(timezone.utc) + timedelta(seconds=60)
    advice = HttpRetryAdvice.from_headers({"Retry-After": format_datetime(future, usegmt=True),
                                           "Retry-After-Ms": "invalid"})
    assert 58 < advice.delay_seconds <= 60
    assert not advice.allows_immediate_replay
    assert HttpRetryAdvice.from_headers({"Retry-After": "invalid"}).delay_seconds is None


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(("headers", "waits"), [
    ({"Retry-After": "7"}, [7]),
    ({"Retry-After-Ms": "1500"}, [1.5]),
    ({"X-Should-Retry": "false"}, []),
    ({"Retry-After": "90"}, []),
    ({}, [0]),
])
def test_http_429_obeys_retry_advice_and_one_request_budget(monkeypatch, stream, headers, waits):
    agent = _agent({"requestMaxRetries": 1, "streamMaxRetries": 3, "retryDelaySec": 0})
    delays = []
    attempts = []

    def unavailable(**_kwargs):
        attempts.append(1)
        raise OpenAIHttpError(429, '{"error":{"code":"rate_limit_exceeded"}}',
                              headers=headers, retry_scope="request")

    monkeypatch.setattr(agent, "_stream_responses_once" if stream else "_curl_post_json_once", unavailable)
    monkeypatch.setattr("src.providers.openai_retry_transport.sleep_with_cancel", lambda delay, _: delays.append(delay))
    request = dict(endpoint="responses", url="https://example.test", headers={}, payload_json="{}")
    with pytest.raises(RuntimeError, match="429"):
        if stream:
            agent._stream_responses_with_retry(**request, stream_handler=None)
        else:
            agent._post_json_with_retry(**request)
    assert delays == waits
    assert len(attempts) == 1 + len(waits)


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("headers", [
    {"Retry-After": "90"}, {"Retry-After-Ms": "50"}, {"X-Should-Retry": "false"}, {},
])
def test_http_503_waits_five_seconds_without_retry_cap(monkeypatch, stream, headers):
    agent = _agent({"maxRetries": 0, "overloadMaxRetries": 0, "retryMaxDelaySec": 0})
    delays, payloads = [], []

    def attempt(**kwargs):
        payloads.append(kwargs["payload_json"])
        if len(payloads) <= 105:
            raise OpenAIHttpError(503, '{"error":{"code":"service_unavailable"}}',
                                  headers=headers, retry_scope="request")
        return _completed_response()

    monkeypatch.setattr(agent, "_stream_responses_once" if stream else "_curl_post_json_once", attempt)
    monkeypatch.setattr("src.providers.model_recovery.sleep_with_cancel", lambda delay, _: delays.append(delay))
    request = dict(endpoint="responses", url="https://example.test", headers={}, payload_json='{"input":"same"}')
    if stream:
        result = agent._stream_responses_with_retry(**request, stream_handler=None)
    else:
        result = agent._post_json_with_retry(**request)
    assert result == _completed_response()
    assert delays == [5] * 105
    assert payloads == [request["payload_json"]] * 106
    retries = [e["retry"] for e in agent.events if e.get("stage") == "model_recovery_retry"]
    assert [e["attempt"] for e in retries] == list(range(1, 106))
    assert all(e["max_retries"] is None and e["reason"] == "model_unavailable" for e in retries)


def test_retry_policy_has_independent_request_and_stream_defaults():
    policy = OpenAIRetryPolicy.from_config({})

    assert policy.request_max_retries == 4
    assert policy.stream_max_retries == 5

    explicit = OpenAIRetryPolicy.from_config(
        {
            "requestMaxRetries": 2,
            "streamMaxRetries": 7,
        }
    )

    assert explicit.request_max_retries == 2
    assert explicit.stream_max_retries == 7


def test_failed_json_response_uses_model_wait_without_resetting_ordinary_retry_budget(monkeypatch):
    agent = _agent({"maxRetries": 1, "retryDelaySec": 2, "retryJitterRatio": 0})
    waits = []
    failures = iter([
        OpenAIHttpError(500, "ordinary failure"),
        {"status": "failed", "error": {"code": "server_is_overloaded"}},
        {"error": {"status_code": 503, "message": "maintenance"}},
        OpenAIHttpError(500, "ordinary failure again"),
    ])

    def post(**_kwargs):
        result = next(failures)
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(agent, "_curl_post_json_once", post)
    monkeypatch.setattr("src.providers.openai_retry_transport.sleep_with_cancel", lambda d, _: waits.append(d))
    monkeypatch.setattr("src.providers.model_recovery.sleep_with_cancel", lambda d, _: waits.append(d))
    with pytest.raises(RuntimeError, match="ordinary failure again"):
        agent._post_json_with_retry(endpoint="responses", url="https://example.test", headers={}, payload_json="{}")
    assert waits == [2, 5, 5]


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("peer_busy", [False, True])
def test_direct_503_defers_peer_failover_until_after_model_wait(monkeypatch, stream, peer_busy):
    agent = _agent({"maxRetries": 0})
    sequence = []
    attempts = iter(["direct", "peer", "direct-recovered"])

    def attempt(**_kwargs):
        source = next(attempts)
        sequence.append(source)
        if source == "direct" or (source == "peer" and peer_busy):
            raise OpenAIHttpError(503, "busy")
        return _completed_response()

    def start(_url, trigger, **kwargs):
        assert trigger == "503" and kwargs["safe"] and kwargs["supported_transport"]
        sequence.append("open-peer")
        return SimpleNamespace(activate=nullcontext, finish=sequence.append)

    route = SimpleNamespace(origin=object(), start=start)
    monkeypatch.setattr("src.providers.openai_retry_transport.create_egress_retry", lambda: route)
    monkeypatch.setattr("src.providers.model_recovery.sleep_with_cancel", lambda delay, _: sequence.append(delay))
    monkeypatch.setattr(agent, "_stream_responses_once" if stream else "_curl_post_json_once", attempt)
    request = dict(endpoint="responses", url="https://example.test", headers={}, payload_json="{}")
    if stream:
        result = agent._stream_responses_with_retry(**request, stream_handler=None)
    else:
        result = agent._post_json_with_retry(**request)
    assert result == _completed_response()
    expected = ["upstream_overloaded", 5, "direct-recovered"] if peer_busy else ["completed"]
    assert sequence == ["direct", 5, "open-peer", "peer", *expected]


@pytest.mark.parametrize("stream", [False, True])
def test_overload_from_peer_waits_before_next_inference_attempt(monkeypatch, stream):
    agent = _agent({"maxRetries": 0})
    sequence = []
    outcomes = iter(["network", "busy", "recovery"])

    def attempt(**_kwargs):
        current = next(outcomes)
        sequence.append(current)
        if current == "network":
            raise OpenAITransportError("TLS handshake") from CurlTransportError("TLS", curl_exit_code=35)
        if current == "busy":
            raise OpenAIHttpError(503, "unavailable")
        return _completed_response()

    def start(_url, trigger, **_kwargs):
        sequence.append(trigger)
        assert trigger == "curl_35"
        return SimpleNamespace(activate=nullcontext, finish=sequence.append)

    route = SimpleNamespace(origin=object(), start=start)
    monkeypatch.setattr("src.providers.openai_retry_transport.create_egress_retry", lambda: route)
    monkeypatch.setattr("src.providers.model_recovery.sleep_with_cancel", lambda delay, _: sequence.append(delay))
    monkeypatch.setattr(agent, "_stream_responses_once" if stream else "_curl_post_json_once", attempt)
    request = dict(endpoint="responses", url="https://example.test", headers={}, payload_json="{}")
    if stream:
        result = agent._stream_responses_with_retry(**request, stream_handler=None)
    else:
        result = agent._post_json_with_retry(**request)
    assert result == _completed_response()
    assert sequence == ["network", "curl_35", "busy", "upstream_overloaded", 5, "recovery"]


def test_transport_timeouts_separate_request_stream_idle_and_websocket_connect():
    defaults = OpenAITransportTimeouts.from_config({})

    assert defaults.request_seconds == 60
    assert defaults.stream_idle_seconds == 300
    assert defaults.websocket_connect_seconds == 15
    assert defaults.first_byte_seconds is None

    configured = OpenAITransportTimeouts.from_config(
        {
            "timeoutMs": 1_000,
            "streamIdleTimeoutMs": 2_000,
            "websocketConnectTimeoutMs": 3_000,
            "firstByteTimeoutMs": 12_050,
        }
    )

    assert configured.request_seconds == 1
    assert configured.stream_idle_seconds == 2
    assert configured.websocket_connect_seconds == 3
    assert configured.first_byte_seconds == 12.05


def test_first_byte_timeout_reaches_openai_curl_without_shortening_stream_idle(monkeypatch):
    agent = _agent({"firstByteTimeoutMs": 12_050})
    calls = []
    def raw_stream(**kwargs):
        calls.append(kwargs)
        yield 'data'
    monkeypatch.setattr(agent, "_curl_post_sse_raw_lines", raw_stream)
    assert list(agent._curl_post_sse_data_lines(
        url="https://example.test/responses", headers={}, payload_json="{}", timeout_sec=300,
    )) == ['data']
    assert calls[0]["first_byte_timeout_sec"] == 12.05
    assert calls[0]["timeout_sec"] == 300


def test_stream_request_and_stream_failures_use_independent_budgets(monkeypatch):
    agent = _agent(
        {
            "timeoutMs": 1000,
            "requestMaxRetries": 1,
            "streamMaxRetries": 1,
            "retryDelaySec": 0,
            "retryJitterRatio": 0,
        }
    )
    calls = {"count": 0}

    def stream_once(**_kwargs):
        calls["count"] += 1
        if calls["count"] == 1:
            raise OpenAITransportError(
                "request establishment failed",
                retry_scope="request",
            )
        if calls["count"] == 2:
            raise OpenAITransportError(
                "stream disconnected",
                retry_scope="stream",
            )
        return _completed_response()

    monkeypatch.setattr(agent, "_stream_responses_once", stream_once)
    monkeypatch.setattr(
        "src.providers.openai_retry_transport.sleep_with_cancel",
        lambda _delay, _source: None,
    )

    result = agent._stream_responses_with_retry(
        endpoint="responses",
        url="https://api.openai.test/v1/responses",
        headers={},
        payload_json="{}",
        stream_handler=None,
    )

    assert calls["count"] == 3
    assert result["output"][0]["content"][0]["text"] == "ok"
    assert [
        event["stage"]
        for event in agent.events
        if event.get("stage", "").endswith("retry")
    ] == [
        "openai_responses_request_retry",
        "openai_responses_retry",
    ]
