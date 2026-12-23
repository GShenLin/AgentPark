"""Single-read structured transport code extraction and client close error capture for incident reviews."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import inspect
from typing import Any

from src.providers.curl_types import CurlHttpError, CurlTransportError
from src.providers.provider_errors import ProviderHttpError
from src.runtime_cancellation import CancellationRequested
from ..vision_response import VisualRequestError, VisualResponseError

_MIN_HTTP_STATUS = 100
_MAX_HTTP_STATUS = 599
_MIN_CURL_EXIT = 1
_MAX_CURL_EXIT = 999
_MISSING = object()

NameResolver = Callable[[BaseException], tuple[str, str | None]]


def _has_defined_attr(obj: Any, attr: str) -> bool:
    """Check statically whether attr is defined on obj or its MRO without invoking getters."""
    try:
        return inspect.getattr_static(obj, attr, _MISSING) is not _MISSING
    except Exception:
        return True


def _read_optional_attr(obj: Any, attr: str) -> tuple[bool, Any]:
    """Read an optional attribute once; re-raise AttributeError if the attribute is defined."""
    try:
        return True, getattr(obj, attr)
    except AttributeError:
        if _has_defined_attr(obj, attr):
            raise
        return False, None


@dataclass(frozen=True)
class TransportCodes:
    """Single-read structured transport metadata extracted once per terminal failure."""

    http_status: int | None = None
    curl_exit_code: int | None = None
    diagnostic_error: str | None = None


def _read_bounded_int(
    exc: BaseException,
    attr: str,
    *,
    lo: int,
    hi: int,
    resolve_name: NameResolver,
) -> tuple[int | None, str | None]:
    """Read an expected attribute once without masking AttributeError via getattr defaults."""
    try:
        value = getattr(exc, attr)
    except Exception as attr_exc:
        name, _ = resolve_name(attr_exc)
        return None, name
    if type(value) is int and lo <= value <= hi:
        return value, None
    return None, None


def _read_ws_event_flag(exc: BaseException, *, resolve_name: NameResolver) -> tuple[bool, str | None]:
    """Check whether a ProviderHttpError originated from a WebSocket error event."""
    try:
        found, flag = _read_optional_attr(exc, '_from_ws_event')
    except Exception as attr_exc:
        name, _ = resolve_name(attr_exc)
        return False, name
    return (found and flag is True), None


def extract_transport_codes(exc: BaseException, *, resolve_name: NameResolver) -> TransportCodes:
    """Read structured HTTP/curl codes once strictly from their owning transport exception types."""
    if isinstance(exc, VisualRequestError) and not isinstance(exc, VisualResponseError):
        http_status, diag_error = _read_bounded_int(
            exc, 'http_status', lo=_MIN_HTTP_STATUS, hi=_MAX_HTTP_STATUS, resolve_name=resolve_name,
        )
        return TransportCodes(http_status=http_status, diagnostic_error=diag_error)

    if isinstance(exc, ProviderHttpError):
        from_ws_event, flag_err = _read_ws_event_flag(exc, resolve_name=resolve_name)
        if flag_err is not None:
            return TransportCodes(diagnostic_error=flag_err)
        attr = '_explicit_http_status' if from_ws_event else 'status_code'
        http_status, diag_error = _read_bounded_int(
            exc, attr, lo=_MIN_HTTP_STATUS, hi=_MAX_HTTP_STATUS, resolve_name=resolve_name,
        )
        return TransportCodes(http_status=http_status, diagnostic_error=diag_error)

    if isinstance(exc, CurlHttpError):
        http_status, diag_error = _read_bounded_int(
            exc, 'status_code', lo=_MIN_HTTP_STATUS, hi=_MAX_HTTP_STATUS, resolve_name=resolve_name,
        )
        return TransportCodes(http_status=http_status, diagnostic_error=diag_error)

    if isinstance(exc, CurlTransportError):
        curl_exit_code, diag_error = _read_bounded_int(
            exc, 'curl_exit_code', lo=_MIN_CURL_EXIT, hi=_MAX_CURL_EXIT, resolve_name=resolve_name,
        )
        return TransportCodes(curl_exit_code=curl_exit_code, diagnostic_error=diag_error)

    return TransportCodes()


def format_incident_error_label(error_type: str, codes: TransportCodes) -> str:
    """Format a bounded ASCII error label from already-resolved error_type and single-read codes."""
    if codes.http_status is not None:
        return f'{error_type} http={codes.http_status}'
    if codes.curl_exit_code is not None:
        return f'{error_type} curl={codes.curl_exit_code}'
    return error_type


def close_review_client(
    client: Any,
    tracker: Any,
    primary_exc: BaseException | None,
    *,
    cancel: Any = None,
) -> None:
    """Close client once and capture direct, retained, or optional-accessor cleanup faults."""
    direct_exc: Exception | None = None
    try:
        client.close()
    except Exception as exc:
        direct_exc = exc

    retained_exc: Exception | None = None
    try:
        has_consume, consume_fn = _read_optional_attr(client, 'consume_close_error')
        if has_consume and callable(consume_fn):
            maybe_err = consume_fn()
            if isinstance(maybe_err, Exception):
                retained_exc = maybe_err
    except Exception as consume_exc:
        if direct_exc is None:
            direct_exc = consume_exc

    close_exc = direct_exc if direct_exc is not None else retained_exc
    if close_exc is not None:
        if primary_exc is not None:
            tracker.record_close_error(primary_exc, close_exc)
            return
        if cancel is not None and cancel.is_set():
            cancel_exc = CancellationRequested()
            tracker.record_close_error(cancel_exc, close_exc)
            raise cancel_exc
        tracker.mark_phase('client_close')
        raise close_exc
