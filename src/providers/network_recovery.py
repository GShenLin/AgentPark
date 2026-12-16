"""Keep the current node inference request alive while its network route is down."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from functools import wraps
import logging
import time
from typing import Callable, Iterator, Literal
from urllib.parse import urlsplit

from src.runtime_cancellation import is_cancel_requested, raise_if_cancel_requested, sleep_with_cancel
from .curl_types import CurlNetworkError
from .provider_runtime_events import ProviderRetryNotice


PROBE_INTERVAL = 10
_RETRY_DELAY = 1
_NETWORK_ERRORS = {
    5: "Could not resolve the proxy",
    6: "Could not resolve the server",
    7: "Could not connect to the server",
    18: "The connection ended before the transfer completed",
    28: "The network request timed out",
    35: "TLS handshake failed",
    52: "The server returned no response",
    55: "Could not send data to the server",
    56: "Could not receive data from the server",
    92: "The HTTP/2 stream failed",
}


@dataclass(frozen=True)
class NetworkRecoveryNotice:
    stage: Literal["network_retry", "network_reconnecting", "network_reconnected"]
    message: str
    retry: ProviderRetryNotice | None = None


@dataclass(frozen=True)
class NetworkRecovery:
    cancel: object
    notice: Callable[[NetworkRecoveryNotice], None]
    retries: int


_CURRENT: ContextVar[NetworkRecovery | None] = ContextVar("node_network_recovery", default=None)


@contextmanager
def node_network_recovery(
    cancel: object,
    notice: Callable[[NetworkRecoveryNotice], None] | None = None,
    *,
    retries: int = 1,
) -> Iterator[None]:
    if type(retries) is not int or retries < 0:
        raise ValueError("Network request retry count must be a nonnegative integer")
    token = _CURRENT.set(NetworkRecovery(cancel, _log_notice if notice is None else notice, retries))
    try:
        yield
    finally:
        _CURRENT.reset(token)


@contextmanager
def prefer_egress(active):
    """Let the provider try its registered exits before waiting for the direct route."""
    token = _CURRENT.set(None) if active else None
    try:
        yield
    finally:
        if token is not None:
            _CURRENT.reset(token)


def can_resume_unsent(error):
    if _CURRENT.get() is None:
        return False
    while error is not None:
        if getattr(error, "output_started", False):
            return False
        if isinstance(error, CurlNetworkError):
            return error.unsent
        error = error.__cause__
    return False


def _log_notice(notice: NetworkRecoveryNotice) -> None:
    logging.getLogger(__name__).info("%s %s", notice.stage, notice.message)


def _run(operation, transport, options, *, method):
    recovery = _CURRENT.get()
    if recovery is None:
        return operation()
    from src.egress_contracts import using_peer_route
    if using_peer_route():
        return operation()

    def cancelled():
        return (is_cancel_requested(recovery.cancel) or is_cancel_requested(options.get("cancel_event"))
                or is_cancel_requested(transport._cancel_source()))

    attempt = 0
    while True:
        raise_if_cancel_requested(cancelled)
        try:
            return operation()
        except CurlNetworkError as error:
            if not error.unsent and method not in {"GET", "HEAD"}:
                raise
            raise_if_cancel_requested(cancelled)
            if attempt < recovery.retries:
                attempt += 1
                # Curl stderr can contain private URLs and other request details.
                display_error = _NETWORK_ERRORS.get(error.curl_exit_code, "Network connection failed")
                recovery.notice(NetworkRecoveryNotice(
                    stage="network_retry",
                    message=f"{display_error}. Retrying in {_RETRY_DELAY}s (attempt {attempt}/{recovery.retries}).",
                    retry=ProviderRetryNotice(
                        error=display_error,
                        attempt=attempt,
                        max_retries=recovery.retries,
                        retry_at_ms=time.time_ns() // 1_000_000 + _RETRY_DELAY * 1_000,
                    ),
                ))
                sleep_with_cancel(_RETRY_DELAY, cancelled)
                continue
        _wait_for_endpoint(options, recovery, cancelled)


def _wait_for_endpoint(options, recovery, cancelled):
    from .curl_transport import CurlHttpTransport

    url = urlsplit(options["url"])
    host = url.hostname
    authority = f"[{host}]" if ":" in host else host
    if url.port is not None:
        authority += f":{url.port}"
    origin = f"{url.scheme}://{authority}/"
    route = {k: options[k] for k in ("trust_env", "ca_file", "pinned_spki_sha256", "revocation_best_effort")
             if k in options}
    recovery.notice(NetworkRecoveryNotice(
        stage="network_reconnecting",
        message=f"正在尝试重连当前服务，每 {PROBE_INTERVAL} 秒检查一次。",
    ))
    token = _CURRENT.set(None)  # The probe itself is one cancellable exchange.
    try:
        probe = CurlHttpTransport()
        delay = PROBE_INTERVAL
        while True:
            sleep_with_cancel(delay, cancelled)
            started = time.monotonic()
            try:
                probe.request(url=origin, method="HEAD", follow_redirects=False,
                              timeout_sec=5, connect_timeout=5, cancel_event=cancelled, **route)
            except CurlNetworkError:
                delay = max(0, PROBE_INTERVAL - (time.monotonic() - started))
                continue
            raise_if_cancel_requested(cancelled)
            recovery.notice(NetworkRecoveryNotice(
                stage="network_reconnected",
                message="已重新连接当前服务，正在继续当前请求。",
            ))
            return
    finally:
        _CURRENT.reset(token)


def reconnect_request(function):
    @wraps(function)
    def request(self, **options):
        return _run(lambda: function(self, **options), self, options, method=options.get("method", "GET").upper())
    return request


def reconnect_stream_open(function):
    @wraps(function)
    def stream(self, **options):
        def open_stream():
            source = function(self, **options)
            try:
                return source, next(source, None)
            except BaseException:
                source.close()
                raise

        source, first = _run(open_stream, self, options, method="POST")
        try:
            if first is not None:
                yield first
            yield from source
        finally:
            source.close()
    return stream
