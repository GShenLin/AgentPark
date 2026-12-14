from __future__ import annotations

import json
import threading

import pytest

from src.cli_provider_runtime import http_transport
from src.cli_provider_runtime.http_transport import (
    UpstreamHttpError, UpstreamTransportError, iter_sse_data, open_json_request,
    primed_stream, resolve_upstream_request_policy,
)
from src.providers.curl_transport import CurlResponse, CurlTransportError
from src.runtime_cancellation import CancellationRequested


def _open(*, stream: bool):
    return open_json_request(
        url="https://provider.example/v1/responses", headers={},
        payload={"model": "model", "input": "hello", "stream": stream},
        # Provider retry settings must not control a calling Harness's recovery.
        policy=resolve_upstream_request_policy({"timeoutMs": 5000, "maxRetries": 7, "retryDelaySec": 0}),
        stream=stream,
    )


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("failure", ["tls", 400, 429, 503])
def test_each_request_makes_one_upstream_attempt(monkeypatch, stream, failure):
    class Transport:
        attempts = 0

        def post_json_response(self, **kwargs):
            self.attempts += 1
            assert kwargs["timeout_sec"] == 5
            if failure == "tls":
                raise CurlTransportError("schannel: failed to receive handshake")
            return CurlResponse(body='{"error":{"message":"upstream failure"}}', status_code=failure,
                                headers={"retry-after": "17"})

        def stream_sse_data(self, **kwargs):
            yield self.post_json_response(**kwargs)

    transport = Transport()
    monkeypatch.setattr(http_transport, "_CURL", transport)
    error_type = UpstreamTransportError if failure == "tls" else UpstreamHttpError
    for attempt in (1, 2):
        with pytest.raises(error_type) as caught:
            _open(stream=stream)
        assert transport.attempts == attempt
        if failure != "tls":
            assert caught.value.status == failure
            assert caught.value.retry_headers == {"retry-after": "17"}


@pytest.mark.parametrize("stream", [False, True])
def test_cancelled_lease_sends_no_request_and_scope_does_not_leak(monkeypatch, stream):
    cancellation = threading.Event()
    cancellation.set()
    calls = []

    class Transport:
        def post_json_response(self, **kwargs):
            calls.append(kwargs)
            raise CurlTransportError("TLS EOF")

        def stream_sse_data(self, **kwargs):
            self.post_json_response(**kwargs)
            yield "unreachable"

    monkeypatch.setattr(http_transport, "_CURL", Transport())
    with http_transport.upstream_cancellation_scope(cancellation):
        with pytest.raises(CancellationRequested):
            _open(stream=stream)
    assert calls == []
    with pytest.raises(UpstreamTransportError):
        _open(stream=stream)
    assert len(calls) == 1


def test_stream_failure_after_output_is_not_replayed(monkeypatch):
    calls = []

    class Transport:
        def stream_sse_data(self, **kwargs):
            calls.append(kwargs)
            yield json.dumps({"type": "response.created", "response": {"id": "resp"}})
            raise CurlTransportError("TLS EOF after response started")

    monkeypatch.setattr(http_transport, "_CURL", Transport())
    events = iter_sse_data(_open(stream=True))
    assert json.loads(next(events))["type"] == "response.created"
    with pytest.raises(UpstreamTransportError, match="TLS EOF after response started"):
        next(events)
    assert len(calls) == 1


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("status", [401, 403])
def test_rejected_bearer_is_available_only_as_private_recovery_context(monkeypatch, stream, status):
    class Transport:
        def post_json_response(self, **kwargs):
            return CurlResponse('{"error":{"code":"token_revoked"}}', status)

        def stream_sse_data(self, **kwargs):
            yield self.post_json_response(**kwargs)

    monkeypatch.setattr(http_transport, "_CURL", Transport())
    with pytest.raises(UpstreamHttpError) as caught:
        open_json_request(
            url="https://provider.example/v1/responses", headers={"Authorization": "Bearer private-token"},
            payload={"input": "hello"}, policy=resolve_upstream_request_policy({}), stream=stream,
        )
    assert caught.value.rejected_access_token == ("private-token" if status == 401 else None)
    assert not caught.value.output_started
    assert "private-token" not in str(caught.value)
    assert "private-token" not in repr(caught.value)
    assert "private-token" not in str(caught.value.headers)


def test_primed_stream_closes_upstream_when_client_disconnects():
    closed = []

    def frames():
        try:
            yield b"first"
            yield b"second"
        finally:
            closed.append(True)

    with pytest.raises(BrokenPipeError):
        with primed_stream(frames()) as stream:
            assert next(stream) == b"first"
            raise BrokenPipeError()
    assert closed == [True]


def test_response_close_releases_primed_curl_stream(monkeypatch):
    closed = []

    def chunks():
        try:
            yield '{"type":"response.created"}'
            yield '{"type":"response.completed"}'
        finally:
            closed.append(True)

    events = chunks()
    monkeypatch.setattr(http_transport._CURL, "stream_sse_data", lambda **kwargs: events)
    response = _open(stream=True)
    response.close()
    assert closed == [True]


def test_gateway_first_byte_timeout_is_independent_of_stream_idle(monkeypatch):
    seen = []
    def stream(**kwargs):
        seen.append(kwargs)
        yield '{"type":"response.completed"}'
    monkeypatch.setattr(http_transport._CURL, "stream_sse_data", stream)
    policy = resolve_upstream_request_policy({"firstByteTimeoutMs": 12_050})
    response = open_json_request(url="https://example.test/responses", headers={}, payload={},
                                 policy=policy, stream=True)
    response.close()
    assert seen[0]["first_byte_timeout_sec"] == 12.05
    assert seen[0]["timeout_sec"] == 60
