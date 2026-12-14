"""Prime upstream SSE without committing the client to an overloaded stream."""
from itertools import chain

from src.peer_network.egress_origin import overload_trigger
from src.providers.curl_types import connection_failure_trigger
from src.providers.network_recovery import can_resume_unsent, prefer_egress
from src.providers.openai_responses_stream_normalizer import OpenAIResponsesStreamEventNormalizer
from src.providers.responses_stream_events import ResponsesStreamFailure
from src.runtime_cancellation import CancellationRequested


_PREFACE = {"response.created", "response.queued", "response.in_progress", "ping"}
_ERROR_EVENTS = {"response.failed", "response.error", "error"}
_TERMINAL = {"response.completed", "response.incomplete", *_ERROR_EVENTS}


def _event(frame: bytes) -> tuple[str, str | None]:
    first, _, record = frame.partition(b"\n")
    if not first.startswith(b"event: "):
        return "", None
    event = first[7:].decode("utf-8", errors="replace")
    if event not in _ERROR_EVENTS:
        return event, None
    normalizer = OpenAIResponsesStreamEventNormalizer(provider="gateway_responses")
    for line in record.splitlines():
        if line.startswith(b"data: "):
            for item in normalizer.ingest_sse_data(line[6:].decode("utf-8", errors="replace")):
                if isinstance(item, ResponsesStreamFailure):
                    return event, overload_trigger(item.status_code, item.code)
    return event, None


def _prime(stream, responses: bool):
    frames = []
    trigger = None
    for _ in range(8 if responses else 1):
        frame = next(stream, b"")
        if not frame:
            break
        frames.append(frame)
        if not responses:
            break
        event, trigger = _event(frame)
        if trigger or event not in _PREFACE:
            break
    return frames, trigger


class _ObservedStream:
    def __init__(self, frames, source, retry, url, *, responses, attempt=None):
        self.frames, self.source = iter(frames), source
        self.retry, self.url, self.responses, self.attempt = retry, url, responses, attempt
        self.outcome = "cancelled"

    def __iter__(self):
        return self

    def __next__(self):
        try:
            frame = next(self.frames)
        except StopIteration:
            if self.outcome == "cancelled":
                self.outcome = "delivery_unknown" if self.responses else "completed"
            self.close()
            raise
        except CancellationRequested:
            self.close()
            raise
        except Exception:
            self.outcome = "delivery_unknown"
            self.close()
            raise
        if self.responses:
            event, trigger = _event(frame)
            if trigger:
                if self.attempt is None:
                    self.retry.start(self.url, trigger, safe=False)
                self.outcome = "upstream_overloaded"
            elif event in _TERMINAL:
                self.outcome = "completed" if event == "response.completed" else "failed"
        return frame

    def close(self):
        try:
            self.source.close()
        finally:
            if self.attempt is not None:
                self.attempt.finish(self.outcome)


def open_egress_stream(factory, retry, url, *, responses, cancel_source):
    from .http_transport import UpstreamHttpError, UpstreamTransportError

    source = factory()
    original_error = None
    prefix = []
    try:
        with prefer_egress(True):
            prefix, trigger = _prime(source, responses)
    except (UpstreamHttpError, UpstreamTransportError) as exc:
        source.close()
        trigger = (exc.immediate_retry_trigger
                   if isinstance(exc, UpstreamHttpError) else connection_failure_trigger(exc))
        if trigger is None:
            raise
        original_error = exc
    if not trigger:
        return _ObservedStream(chain(prefix, source), source, retry, url, responses=responses)

    source.close()
    next_peer = False
    while True:
        attempt = retry.start(url, trigger, safe=True, cancel_source=cancel_source, next_peer=next_peer)
        if attempt is None:
            if original_error is not None:
                if can_resume_unsent(original_error):
                    source = factory()
                    return _ObservedStream(source, source, retry, url, responses=responses)
                raise original_error
            return iter(prefix)

        routed = factory()
        try:
            with attempt.activate():
                frames, peer_trigger = _prime(routed, responses)
            if peer_trigger:
                routed.close()
                attempt.finish("upstream_overloaded")
                prefix, trigger, original_error = frames, peer_trigger, None
                next_peer = True
                continue
            return _ObservedStream(chain(frames, routed), routed, retry, url, responses=responses, attempt=attempt)
        except (UpstreamHttpError, UpstreamTransportError) as exc:
            routed.close()
            trigger = (exc.immediate_retry_trigger
                       if isinstance(exc, UpstreamHttpError) else connection_failure_trigger(exc))
            if isinstance(exc, UpstreamTransportError):
                outcome = trigger if trigger in {"timeout_upload", "timeout_first_byte", "timeout_stream_idle"} else (
                    "connection_failed" if trigger else "delivery_unknown")
            else:
                outcome = "upstream_overloaded" if trigger else "failed"
            attempt.finish(outcome)
            if trigger is None:
                raise
            original_error, next_peer = exc, True
        except BaseException as exc:
            routed.close()
            attempt.finish("cancelled" if isinstance(exc, CancellationRequested) else "failed")
            raise
