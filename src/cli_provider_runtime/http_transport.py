from __future__ import annotations

# Single-attempt HTTP primitives. Calling runtimes own retry and recovery.
import io
import json
import select
import socket
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from itertools import chain
from typing import Any, BinaryIO, Callable, Iterable, Iterator

from src.providers.curl_transport import CurlHttpTransport
from src.providers.curl_transport import CurlResponse
from src.providers.curl_transport import CurlTransportError
from src.providers.curl_types import connection_failure_trigger
from src.egress_contracts import overload_trigger
from src.providers.http_retry_advice import HttpRetryAdvice
from src.providers.openai_retry_policy import OpenAITransportTimeouts
from src.providers.network_recovery import can_resume_unsent, node_network_recovery, prefer_egress
from src.runtime_cancellation import CancellationRequested, is_cancel_requested, raise_if_cancel_requested
from .stream_errors import safe_retry_headers


class UpstreamHttpError(RuntimeError):
    def __init__(
        self, status: int, body: bytes, headers: dict[str, str] | None = None,
        *, rejected_access_token: str | None = None, output_started: bool = False,
    ) -> None:
        self.status = int(status)
        self.body = bytes(body)
        self.headers = dict(headers or {})
        # Private recovery context; never include request credentials in the error text.
        self.rejected_access_token = rejected_access_token
        self.output_started = output_started
        text = self.body.decode("utf-8", errors="replace")
        super().__init__(f"Upstream HTTP {self.status}: {text}")

    @property
    def error_code(self) -> str:
        try:
            body = json.loads(self.body)
        except (ValueError, UnicodeError):
            return ""
        details = body.get("error") if isinstance(body, dict) else None
        if isinstance(details, dict):
            return str(details.get("code") or details.get("type") or "").strip().lower()
        return ""

    @property
    def immediate_retry_trigger(self) -> str | None:
        if not HttpRetryAdvice.from_headers(self.headers).allows_immediate_replay:
            return None
        return overload_trigger(self.status, self.error_code)

    @property
    def retry_headers(self) -> dict[str, str]:
        """Preserve the provider's retry instructions without forwarding hop-by-hop headers."""
        return safe_retry_headers(self.headers)


class UpstreamTransportError(RuntimeError):
    pass


@dataclass(frozen=True)
class UpstreamRequestPolicy:
    timeout_seconds: float
    provider_id: str = ""
    first_byte_seconds: float | None = None


@dataclass
class UpstreamResponse:
    status: int
    headers: dict[str, str]
    body: BinaryIO

    def close(self) -> None:
        self.body.close()


class _StreamingBody:
    def __init__(self, chunks: Iterable[bytes], *, initial: bytes = b"") -> None:
        self._chunks = iter(chunks)
        self._buffer = bytearray(initial)
        self._closed = False

    def readline(self) -> bytes:
        if self._closed:
            return b""
        while True:
            newline = self._buffer.find(b"\n")
            if newline >= 0:
                end = newline + 1
                line = bytes(self._buffer[:end])
                del self._buffer[:end]
                return line
            try:
                self._buffer.extend(next(self._chunks))
            except StopIteration:
                if not self._buffer:
                    return b""
                line = bytes(self._buffer)
                self._buffer.clear()
                return line

    def read(self) -> bytes:
        if self._closed:
            return b""
        output = bytearray(self._buffer)
        self._buffer.clear()
        for chunk in self._chunks:
            output.extend(chunk)
        return bytes(output)

    def close(self) -> None:
        self._closed = True
        self._buffer.clear()
        closer = getattr(self._chunks, "close", None)
        if callable(closer):
            closer()


_CANCEL_SOURCE = ContextVar("cli_upstream_cancel_source", default=None)


def _upstream_cancel_requested() -> bool:
    return is_cancel_requested(_CANCEL_SOURCE.get())


_CURL = CurlHttpTransport()
_CURL.cancel_check = _upstream_cancel_requested


@contextmanager
def upstream_cancellation_scope(cancel_source, *, client_socket=None):
    """Keep cancellation attached through lazy stream consumption."""
    def cancelled():
        if is_cancel_requested(cancel_source):
            return True
        if client_socket is None:
            return False
        try:
            readable, _, _ = select.select([client_socket], [], [], 0)
            return bool(readable) and not client_socket.recv(1, socket.MSG_PEEK)
        except (OSError, ValueError):
            return True

    token = _CANCEL_SOURCE.set(cancelled)
    try:
        with node_network_recovery(cancelled):
            yield
    finally:
        _CANCEL_SOURCE.reset(token)


@contextmanager
def primed_stream(chunks: Iterable[bytes]) -> Iterator[Iterator[bytes]]:
    """Open lazy upstream IO before committing HTTP headers, and close it on disconnect."""
    iterator = iter(chunks)
    try:
        first = next(iterator, None)
        yield iter(()) if first is None else chain((first,), iterator)
    finally:
        closer = getattr(iterator, "close", None)
        if callable(closer):
            closer()


def resolve_upstream_request_policy(config: dict[str, Any]) -> UpstreamRequestPolicy:
    try:
        timeout_seconds = float(config.get("timeoutMs", 60000)) / 1000.0
    except (TypeError, ValueError):
        timeout_seconds = 60.0
    return UpstreamRequestPolicy(
        timeout_seconds=max(1.0, timeout_seconds),
        provider_id=str(config.get("providerId") or "").strip(),
        first_byte_seconds=OpenAITransportTimeouts.from_config({
            key: config[key] for key in ("firstByteTimeoutMs",) if key in config
        }).first_byte_seconds,
    )


def _transport_for(policy: UpstreamRequestPolicy) -> CurlHttpTransport:
    if not policy.provider_id:
        return _CURL
    transport = CurlHttpTransport()
    transport.provider_id = policy.provider_id
    transport.cancel_check = _upstream_cancel_requested
    return transport


def open_json_request(
    *,
    url: str,
    headers: dict[str, str],
    payload: dict[str, Any],
    policy: UpstreamRequestPolicy,
    stream: bool,
    responses_egress: bool = False,
    on_response_headers: Callable[[dict[str, str]], None] | None = None,
) -> UpstreamResponse:
    from src.peer_network.egress_origin import EgressRetry
    from .egress_stream import open_egress_stream

    payload_json = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    request_headers = {"Content-Type": "application/json", "Accept": "text/event-stream, application/json"}
    request_headers.update(headers)
    retry = EgressRetry()
    if stream:
        def stream_once():
            return iter(_stream_request(
                url=url, headers=request_headers, payload_json=payload_json, policy=policy,
                on_response_headers=on_response_headers,
            ))

        chunks = (open_egress_stream(stream_once, retry, url, responses=responses_egress,
                                     cancel_source=_CANCEL_SOURCE.get())
                  if retry.origin is not None else stream_once())
        # Keep the iterator as the body's owner so close() reaches curl and its tunnel.
        first_chunk = next(chunks, b"")
        body = _StreamingBody(chunks, initial=first_chunk)
        return UpstreamResponse(status=200, headers={"content-type": "text/event-stream"}, body=body)  # type: ignore[arg-type]

    def post_once():
        return _post_request(
            url=url,
            headers=request_headers,
            payload_json=payload_json,
            policy=policy,
        )

    try:
        with prefer_egress(retry.origin is not None):
            response = post_once()
    except (UpstreamHttpError, UpstreamTransportError) as exc:
        error = exc
        next_peer = False
        while True:
            trigger = (error.immediate_retry_trigger
                       if isinstance(error, UpstreamHttpError) else connection_failure_trigger(error))
            attempt = retry.start(url, trigger, safe=True, cancel_source=_CANCEL_SOURCE.get(),
                                  next_peer=next_peer) if trigger else None
            if attempt is None:
                if retry.origin is not None and can_resume_unsent(error):
                    response = post_once()
                    break
                raise error
            outcome = "failed"
            try:
                with attempt.activate():
                    response = post_once()
                outcome = "completed"
                break
            except (UpstreamHttpError, UpstreamTransportError) as peer_error:
                retry_trigger = (peer_error.immediate_retry_trigger
                                 if isinstance(peer_error, UpstreamHttpError)
                                 else connection_failure_trigger(peer_error))
                if retry_trigger is None:
                    outcome = "delivery_unknown" if isinstance(peer_error, UpstreamTransportError) else "failed"
                    raise
                outcome = "connection_failed" if isinstance(peer_error, UpstreamTransportError) else "upstream_overloaded"
                error, next_peer = peer_error, True
            except CancellationRequested:
                outcome = "cancelled"
                raise
            finally:
                attempt.finish(outcome)
    if callable(on_response_headers):
        on_response_headers(dict(response.headers))
    return UpstreamResponse(
        status=response.status_code,
        headers=dict(response.headers),
        body=io.BytesIO(response.body.encode("utf-8")),
    )


def _post_request(
    *,
    url: str,
    headers: dict[str, str],
    payload_json: str,
    policy: UpstreamRequestPolicy,
) -> CurlResponse:
    raise_if_cancel_requested(_CANCEL_SOURCE.get())
    try:
        response = _transport_for(policy).post_json_response(
            url=url,
            headers=headers,
            payload_json=payload_json,
            timeout_sec=policy.timeout_seconds,
        )
    except CurlTransportError as exc:
        raise UpstreamTransportError(f"Upstream curl request failed: {exc}") from exc
    if response.status_code < 200 or response.status_code >= 300:
        raise UpstreamHttpError(
            response.status_code, response.body.encode("utf-8"), response.headers,
            rejected_access_token=(headers.get("Authorization", "").removeprefix("Bearer ") or None)
            if response.status_code == 401 else None,
        )
    return response


def _stream_request(
    *,
    url: str,
    headers: dict[str, str],
    payload_json: str,
    policy: UpstreamRequestPolicy,
    on_response_headers: Callable[[dict[str, str]], None] | None = None,
) -> Iterator[bytes]:
    raise_if_cancel_requested(_CANCEL_SOURCE.get())
    events = None
    output_started = False
    try:
        events = iter(_transport_for(policy).stream_sse_data(
            url=url,
            headers=headers,
            payload_json=payload_json,
            timeout_sec=policy.timeout_seconds,
            first_byte_timeout_sec=policy.first_byte_seconds,
        ))
        for item in events:
            if isinstance(item, CurlResponse):
                if item.status_code < 200 or item.status_code >= 300:
                    raise UpstreamHttpError(
                        item.status_code, item.body.encode("utf-8"), item.headers,
                        rejected_access_token=(headers.get("Authorization", "").removeprefix("Bearer ") or None)
                        if item.status_code == 401 else None,
                        output_started=output_started,
                    )
                if callable(on_response_headers):
                    on_response_headers(dict(item.headers))
                return
            output_started = True
            yield _sse_frame(item)
    except CurlTransportError as exc:
        raise UpstreamTransportError(f"Upstream curl request failed: {exc}") from exc
    finally:
        closer = getattr(events, "close", None)
        if callable(closer):
            closer()


def _sse_frame(data: str) -> bytes:
    event_type = ""
    try:
        payload = json.loads(data)
        if isinstance(payload, dict):
            event_type = str(payload.get("type") or "").strip()
    except json.JSONDecodeError:
        pass
    event_line = f"event: {event_type}\n" if event_type else ""
    return f"{event_line}data: {data}\n\n".encode("utf-8")


def read_json_response(response: UpstreamResponse) -> dict[str, Any]:
    try:
        raw = response.body.read()
    finally:
        response.close()
    try:
        value = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RuntimeError("Upstream response is not valid UTF-8 JSON.") from exc
    if not isinstance(value, dict):
        raise RuntimeError("Upstream JSON response must be an object.")
    return value


def iter_sse_data(response: UpstreamResponse):
    try:
        data_lines: list[str] = []
        while True:
            raw = response.body.readline()
            if not raw:
                if data_lines:
                    yield "\n".join(data_lines)
                return
            line = raw.decode("utf-8", errors="strict").rstrip("\r\n")
            if not line:
                if data_lines:
                    yield "\n".join(data_lines)
                    data_lines.clear()
                continue
            if line.startswith("data:"):
                data_lines.append(line[5:].lstrip())
    finally:
        response.close()


def copy_response_lines(response: UpstreamResponse):
    try:
        while True:
            line = response.body.readline()
            if not line:
                return
            yield line
    finally:
        response.close()
