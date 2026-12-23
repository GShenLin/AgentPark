"""Trusted-type, range-bounded transport, provider, preflight, and lifecycle error classification.

Reads structured metadata strictly from trusted exception types within valid
numeric/enum bounds. Rejects overridable ``str`` subclasses before comparison,
hashing, or normalization, distinguishes WebSocket event errors from genuine
HTTP handshakes via explicit event metadata, and records getter/type faults
visibly in ``metadata_errors``.
"""
from __future__ import annotations

import inspect
import json
from typing import Any

from src.providers.curl_types import CurlHttpError, CurlTransportError, CurlTransportTimeout
from src.providers.openai_transport_errors import OpenAIHttpError, OpenAITransportError
from src.providers.provider_errors import ProviderHttpError
from ..structured_review_trace import safe_exception_name
from ..vision_response import (
    VisualPreflightError,
    VisualRequestError,
    VisualResponseError,
    VisualStreamError,
)

_MISSING = object()
_MAX_CURL_EXIT_CODE = 999

_TRUSTED_TOOL_RESPONSE_REASONS: dict[str, str] = {
    k: k for k in (
        'wrong_or_missing_tool_call', 'incomplete_tool_call', 'empty_tool_arguments',
        'missing_choices', 'invalid_tool_response',
    )
}
_TRUSTED_REQUEST_REASONS: dict[str, str] = {
    k: k for k in ('provider_http_error', 'invalid_tool_schema', 'request_error')
}
_TRUSTED_PREFLIGHT_REASONS: dict[str, str] = {
    k: k for k in ('credential_error', 'provider_config_error', 'request_preflight_error')
}
_TRUSTED_TIMEOUT_PHASES: dict[str, str] = {
    k: k for k in ('upload', 'first_byte', 'stream_idle', 'request')
}


def _read_exc_attr(exc: BaseException, name: str, meta_errors: list[dict[str, str]]) -> Any:
    """Safely read one expected metadata attribute without hiding broken getters."""
    try:
        if inspect.getattr_static(exc, name, _MISSING) is _MISSING:
            return None
        return getattr(exc, name)
    except Exception as attr_exc:
        meta_errors.append({'attr': name, 'error_type': safe_exception_name(attr_exc)})
        return None


def _exact_str(raw: Any, attr: str, meta_errors: list[dict[str, str]]) -> str | None:
    """Accept only built-in ``str`` values so subclasses cannot spoof equality, hashing, or methods."""
    if raw is None:
        return None
    if type(raw) is str:
        return raw
    meta_errors.append({'attr': attr, 'reason': 'invalid_type'})
    return None


def _canonical_enum(
    raw: Any,
    table: dict[str, str],
    attr: str,
    meta_errors: list[dict[str, str]],
) -> str | None:
    exact = _exact_str(raw, attr, meta_errors)
    return table.get(exact) if exact is not None else None


def _valid_http_status(raw: Any, meta_errors: list[dict[str, str]], attr: str = 'http_status') -> int | None:
    if raw is None:
        return None
    if type(raw) is int and 100 <= raw <= 599:
        return raw
    meta_errors.append({'attr': attr, 'reason': 'out_of_range'})
    return None


def _valid_curl_exit_code(exc: CurlTransportError, meta_errors: list[dict[str, str]]) -> int | None:
    raw = _read_exc_attr(exc, 'curl_exit_code', meta_errors)
    if raw is None:
        return None
    if type(raw) is int and 0 <= raw <= _MAX_CURL_EXIT_CODE:
        return raw
    meta_errors.append({'attr': 'curl_exit_code', 'reason': 'out_of_range'})
    return None


def _attach_meta_errors(out: dict[str, Any], meta_errors: list[dict[str, str]]) -> dict[str, Any]:
    if meta_errors:
        out['metadata_errors'] = meta_errors
    return out


def read_pending_close_error(client: Any) -> tuple[Exception | None, Exception | None]:
    """Inspect and invoke ``client.consume_close_error`` at most once without calling ``bool(exc)``.

    Returns ``(pending_close_exc, reader_failure_exc)``.
    """
    try:
        if inspect.getattr_static(client, 'consume_close_error', _MISSING) is _MISSING:
            return None, None
        consume = getattr(client, 'consume_close_error')
        if not callable(consume):
            return None, None
        pending = consume()
    except Exception as read_exc:
        return None, read_exc
    return (pending if isinstance(pending, Exception) else None), None


def classify_tool_response_error(exc: VisualResponseError) -> dict[str, Any]:
    """Classify VisualResponseError strictly via trusted reason_code; never match raw message text."""
    meta_errors: list[dict[str, str]] = []
    raw_code = _read_exc_attr(exc, 'reason_code', meta_errors)
    reason = _canonical_enum(raw_code, _TRUSTED_TOOL_RESPONSE_REASONS, 'reason_code', meta_errors) or 'invalid_tool_response'
    return _attach_meta_errors({
        'stage': 'tool_response',
        'kind': 'response_error',
        'error_type': 'VisualResponseError',
        'reason': reason,
    }, meta_errors)


def _classify_ws_event_error(
    exc: OpenAIHttpError,
    err_type: str,
    meta_errors: list[dict[str, str]],
) -> dict[str, Any]:
    """Classify a WebSocket error event strictly from explicit wire status/code fields."""
    raw_status = _read_exc_attr(exc, '_explicit_http_status', meta_errors)
    status = _valid_http_status(raw_status, meta_errors, attr='_explicit_http_status')
    raw_code = _exact_str(
        _read_exc_attr(exc, '_explicit_error_code', meta_errors),
        '_explicit_error_code',
        meta_errors,
    )
    is_schema = (
        status in (None, 400)
        and raw_code is not None
        and raw_code.strip().lower() == 'invalid_function_parameters'
    )
    if is_schema:
        out: dict[str, Any] = {
            'stage': 'request',
            'kind': 'request_error',
            'error_type': err_type,
            'reason': 'invalid_tool_schema',
        }
        if status is not None:
            out['http_status'] = status
        return _attach_meta_errors(out, meta_errors)
    if status is not None:
        return _attach_meta_errors({
            'stage': 'request',
            'kind': 'request_error',
            'error_type': err_type,
            'reason': 'provider_http_error',
            'http_status': status,
        }, meta_errors)
    return _attach_meta_errors({
        'stage': 'request',
        'kind': 'stream_error',
        'error_type': err_type,
        'reason': 'stream_error',
    }, meta_errors)


def classify_non_schema_error(
    exc: Exception,
    *,
    stage: str = 'request',
    substage: str | None = None,
) -> dict[str, Any]:
    """Classify lifecycle, preflight, HTTP/SSE/WS, transport, or runtime errors safely."""
    err_type = safe_exception_name(exc)
    # 1. Non-request lifecycle stages ALWAYS keep their own stage (never reclassified as transport/schema).
    if stage == 'setup':
        return {'stage': 'setup', 'kind': 'setup_error', 'error_type': err_type, 'reason': 'review_setup_failed'}
    if stage == 'retry_prompt':
        return {'stage': 'retry_prompt', 'kind': 'retry_prompt_error', 'error_type': err_type, 'reason': 'retry_prompt_failed'}
    if stage == 'save_strategy':
        return {'stage': 'save_strategy', 'kind': 'save_error', 'error_type': err_type, 'reason': 'strategy_save_failed'}
    if stage == 'study_save':
        return {'stage': 'study_save', 'kind': 'save_error', 'error_type': err_type, 'reason': 'bindings_save_failed'}
    if stage == 'client_close':
        return {'stage': 'client_close', 'kind': 'close_error', 'error_type': err_type, 'reason': 'client_close_failed'}
    if stage == 'post_review_learning':
        out: dict[str, Any] = {'stage': 'post_review_learning', 'kind': 'learning_error', 'error_type': err_type, 'reason': 'learning_failed'}
        if substage:
            out['substage'] = substage
        return out

    # 2. Structured preflight, tool response, SSE/HTTP/WebSocket request, and transport exceptions.
    meta_errors: list[dict[str, str]] = []
    if isinstance(exc, VisualPreflightError):
        raw_code = _read_exc_attr(exc, 'reason_code', meta_errors)
        reason = _canonical_enum(raw_code, _TRUSTED_PREFLIGHT_REASONS, 'reason_code', meta_errors) or 'request_preflight_error'
        return _attach_meta_errors({
            'stage': 'request', 'kind': 'preflight_error', 'error_type': err_type, 'reason': reason,
        }, meta_errors)

    if isinstance(exc, VisualResponseError):
        return classify_tool_response_error(exc)

    if isinstance(exc, VisualStreamError):
        raw_code = _read_exc_attr(exc, 'reason_code', meta_errors)
        reason_code = _canonical_enum(raw_code, _TRUSTED_REQUEST_REASONS, 'reason_code', meta_errors)
        status = _valid_http_status(_read_exc_attr(exc, 'http_status', meta_errors), meta_errors)
        if status is not None or reason_code in ('provider_http_error', 'invalid_tool_schema'):
            reason = reason_code or 'provider_http_error'
            out = {'stage': 'request', 'kind': 'request_error', 'error_type': err_type, 'reason': reason}
            if status is not None:
                out['http_status'] = status
            return _attach_meta_errors(out, meta_errors)
        return _attach_meta_errors({
            'stage': 'request', 'kind': 'stream_error', 'error_type': err_type, 'reason': 'stream_error',
        }, meta_errors)

    if isinstance(exc, VisualRequestError):
        raw_code = _read_exc_attr(exc, 'reason_code', meta_errors)
        reason_code = _canonical_enum(raw_code, _TRUSTED_REQUEST_REASONS, 'reason_code', meta_errors)
        status = _valid_http_status(_read_exc_attr(exc, 'http_status', meta_errors), meta_errors)
        reason = reason_code or ('provider_http_error' if status is not None else 'request_error')
        out = {'stage': 'request', 'kind': 'request_error', 'error_type': err_type, 'reason': reason}
        if status is not None:
            out['http_status'] = status
        return _attach_meta_errors(out, meta_errors)

    if isinstance(exc, OpenAIHttpError):
        raw_from_ws = _read_exc_attr(exc, '_from_ws_event', meta_errors)
        if type(raw_from_ws) is bool and raw_from_ws:
            return _classify_ws_event_error(exc, err_type, meta_errors)

    if isinstance(exc, (OpenAIHttpError, ProviderHttpError, CurlHttpError)):
        status = _valid_http_status(_read_exc_attr(exc, 'status_code', meta_errors), meta_errors, attr='status_code')
        provider_code = _exact_str(_read_exc_attr(exc, 'provider_code', meta_errors), 'provider_code', meta_errors)
        norm_code = provider_code.strip().lower() if provider_code is not None else ''
        is_schema = status == 400 and norm_code == 'invalid_function_parameters'
        out = {
            'stage': 'request',
            'kind': 'request_error',
            'error_type': err_type,
            'reason': 'invalid_tool_schema' if is_schema else 'provider_http_error',
        }
        if status is not None:
            out['http_status'] = status
        return _attach_meta_errors(out, meta_errors)

    if isinstance(exc, CurlTransportTimeout):
        out = {'stage': 'request', 'kind': 'transport_error', 'error_type': err_type, 'reason': 'transport_timeout'}
        phase = _canonical_enum(_read_exc_attr(exc, 'phase', meta_errors), _TRUSTED_TIMEOUT_PHASES, 'phase', meta_errors)
        if phase is not None:
            out['timeout_phase'] = phase
        code = _valid_curl_exit_code(exc, meta_errors)
        if code is not None:
            out['curl_exit_code'] = code
        return _attach_meta_errors(out, meta_errors)

    if isinstance(exc, CurlTransportError):
        code = _valid_curl_exit_code(exc, meta_errors)
        out = {
            'stage': 'request',
            'kind': 'transport_error',
            'error_type': err_type,
            'reason': 'transport_timeout' if code == 28 else 'transport_error',
        }
        if code is not None:
            out['curl_exit_code'] = code
        return _attach_meta_errors(out, meta_errors)

    if isinstance(exc, OpenAITransportError):
        return {'stage': 'request', 'kind': 'transport_error', 'error_type': err_type, 'reason': 'transport_error'}

    if isinstance(exc, json.JSONDecodeError):
        return {
            'stage': 'request' if stage in ('request', 'debrief_review', 'meter_identification', 'study_read') else stage,
            'kind': 'response_error',
            'error_type': 'JSONDecodeError',
            'reason': 'invalid_response_json',
        }

    if stage == 'request' and isinstance(exc, RuntimeError):
        return {'stage': 'request', 'kind': 'request_error', 'error_type': err_type, 'reason': 'provider_unavailable'}
    if stage == 'request' and isinstance(exc, ValueError):
        return {'stage': 'request', 'kind': 'request_error', 'error_type': 'ValueError', 'reason': 'malformed_request_or_response'}
    out = {'stage': stage, 'kind': 'unexpected_error', 'error_type': err_type, 'reason': 'unexpected_error'}
    if substage:
        out['substage'] = substage
    return out
