from contextlib import contextmanager
import json

import pytest

from src.cli_provider_runtime.egress_stream import open_egress_stream
from src.cli_provider_runtime.http_transport import UpstreamHttpError, UpstreamTransportError
from src.providers.curl_types import CurlTransportError, CurlTransportTimeout


URL = "https://model.example.test/v1/responses"


def frame(kind, **fields):
    return f"event: {kind}\ndata: {json.dumps(dict(type=kind, **fields))}\n\n".encode()


CREATED = frame("response.created", response={"id": "response"})
DELTA = frame("response.output_text.delta", delta="answer")
DONE = frame("response.completed", response={"status": "completed"})
OVERLOAD = frame("response.failed", response={"status": "failed", "error": {
    "code": "server_is_overloaded", "message": "overloaded",
}})


class Route:
    def __init__(self):
        self.active = False
        self.outcome = None

    @contextmanager
    def activate(self):
        self.active = True
        try:
            yield
        finally:
            self.active = False

    def finish(self, outcome):
        self.outcome = outcome


class Retry:
    def __init__(self, route=None):
        self.route = route
        self.calls = []

    def start(self, url, trigger, *, safe, cancel_source=None, next_peer=False):
        self.calls.append((url, trigger, safe))
        return self.route if safe else None


def test_responses_sse_preface_is_replaced_by_routed_stream():
    route = Route()
    retry = Retry(route)
    invoked = []

    def streams():
        invoked.append(route.active)
        if route.active:
            yield CREATED
            yield DELTA
            yield DONE
        else:
            yield CREATED
            yield OVERLOAD

    stream = open_egress_stream(streams, retry, URL, responses=True, cancel_source=None)
    assert list(stream) == [CREATED, DELTA, DONE]
    assert invoked == [False, True]
    assert retry.calls == [(URL, "server_is_overloaded", True)]
    assert route.outcome == "completed"


def test_late_overload_is_recorded_without_reopening_a_stream():
    retry = Retry(Route())

    def streams():
        yield CREATED
        yield DELTA
        yield OVERLOAD

    stream = open_egress_stream(streams, retry, URL, responses=True, cancel_source=None)
    assert list(stream) == [CREATED, DELTA, OVERLOAD]
    assert retry.calls == [(URL, "server_is_overloaded", False)]
    assert retry.route.outcome is None


def test_http_503_with_no_available_route_preserves_the_upstream_error():
    retry = Retry()
    original = UpstreamHttpError(503, b"unavailable")

    def streams():
        yield from ()
        raise original

    with pytest.raises(UpstreamHttpError) as caught:
        open_egress_stream(streams, retry, URL, responses=True, cancel_source=None)
    assert caught.value is original
    assert retry.calls == [(URL, "503", True)]


def test_closing_a_partly_read_routed_stream_releases_it():
    route = Route()
    retry = Retry(route)
    closed = []

    def streams():
        if not route.active:
            yield OVERLOAD
            return
        try:
            yield DELTA
            yield DONE
        finally:
            closed.append(True)

    stream = open_egress_stream(streams, retry, URL, responses=True, cancel_source=None)
    assert next(stream) == DELTA
    stream.close()
    assert closed == [True]
    assert route.outcome == "cancelled"


@pytest.mark.parametrize("failure", [35, 28, "stream_idle"])
def test_late_transport_error_does_not_replay_partial_output(failure):
    retry = Retry(Route())

    def streams():
        yield CREATED
        yield DELTA
        try:
            if isinstance(failure, str):
                raise CurlTransportTimeout("deadline expired", phase=failure)
            raise CurlTransportError("connection failed", curl_exit_code=failure)
        except CurlTransportError as cause:
            raise UpstreamTransportError("connection failed") from cause

    stream = open_egress_stream(streams, retry, URL, responses=True, cancel_source=None)
    assert next(stream) == CREATED
    assert next(stream) == DELTA
    with pytest.raises(UpstreamTransportError):
        next(stream)
    assert retry.calls == []


@pytest.mark.parametrize("failure", [35, 28, "first_byte"])
def test_initial_transport_error_without_a_peer_preserves_original_error(failure):
    retry = Retry()
    original = UpstreamTransportError("TLS handshake failed")
    original.__cause__ = (CurlTransportTimeout("deadline expired", phase=failure) if isinstance(failure, str)
                          else CurlTransportError("TLS handshake failed", curl_exit_code=failure))

    def streams():
        yield from ()
        raise original

    with pytest.raises(UpstreamTransportError) as caught:
        open_egress_stream(streams, retry, URL, responses=True, cancel_source=None)
    assert caught.value is original
    assert retry.calls == [(URL, f"timeout_{failure}" if isinstance(failure, str) else f"curl_{failure}", True)]


def test_timeout_during_buffered_preface_discards_it_and_opens_peer_stream():
    route, closed = Route(), []
    retry = Retry(route)
    original_preface = frame("response.created", response={"id": "original-response"})
    def streams():
        if route.active:
            yield CREATED
            yield DELTA
            yield DONE
            return
        try:
            yield original_preface
            try:
                raise CurlTransportTimeout("idle deadline expired", phase="stream_idle")
            except CurlTransportTimeout as cause:
                raise UpstreamTransportError("deadline expired") from cause
        finally:
            closed.append(True)
    assert list(open_egress_stream(streams, retry, URL, responses=True, cancel_source=None)) == [CREATED, DELTA, DONE]
    assert closed == [True]
    assert retry.calls == [(URL, "timeout_stream_idle", True)]
    assert route.outcome == "completed"
