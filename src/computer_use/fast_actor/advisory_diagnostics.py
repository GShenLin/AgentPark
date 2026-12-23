"""Bounded, closed-set diagnostic synthesis for ParallelAdvisor visual review failures.

Every emitted diagnostic string is synthesized strictly from trusted exception
types, explicit structured metadata (allowlisted reason codes, valid HTTP status
codes, bounded curl exit codes, and allowlisted timeout phases), and allowlisted
Pydantic schema paths for advisory models. Dynamic class names, model-returned
tool names, raw HTTP bodies, credentials, image payloads, filesystem paths,
unknown JSON keys, and unvetted exception messages are never echoed or matched.
"""
from __future__ import annotations

from typing import Any

from pydantic import ValidationError

from src.providers.curl_types import (
    CurlHttpError,
    CurlNetworkError,
    CurlTransportError,
    CurlTransportTimeout,
)
from src.providers.openai_transport_errors import (
    OpenAIHttpError,
    OpenAIResponseIncompleteError,
    OpenAITransportError,
)
from src.providers.provider_errors import ProviderConfigError, ProviderHttpError
from .advisory_schema_errors import MAX_ADVISORY_ERROR_CHARS, format_advisory_validation_error
from .structured_review_trace import StructuredReviewExpired, safe_exception_name
from .vision_response import (
    VisualPreflightError,
    VisualRequestError,
    VisualResponseError,
    VisualStreamError,
)

__all__ = ['MAX_ADVISORY_ERROR_CHARS', 'format_advisory_error']

_MIN_HTTP_STATUS = 100
_MAX_HTTP_STATUS = 599
_MIN_CURL_EXIT = 1
_MAX_CURL_EXIT = 255

_TOOL_RESPONSE_REASON_LABELS: dict[str, str] = {
    'wrong_or_missing_tool_call': 'unexpected or missing tool call',
    'incomplete_tool_call': 'incomplete or truncated tool call',
    'empty_tool_arguments': 'empty tool arguments',
    'invalid_tool_response': 'invalid tool response',
}

_PREFLIGHT_REASON_LABELS: dict[str, str] = {
    'credential_error': 'credential resolution failed',
    'request_preflight_error': 'request preflight failed',
    'provider_config_error': 'provider configuration invalid',
}

_TIMEOUT_PHASE_LABELS: dict[str, str] = {
    'upload': 'upload',
    'first_byte': 'first_byte',
    'stream_idle': 'stream_idle',
    'request': 'request',
}


def _read_attr(obj: Any, name: str) -> Any:
    try:
        return getattr(obj, name, None)
    except Exception:
        return None


def _read_bounded_int(obj: Any, name: str, *, lo: int, hi: int) -> int | None:
    value = _read_attr(obj, name)
    if type(value) is int and lo <= value <= hi:
        return value
    return None


def _read_str_attr(obj: Any, name: str) -> str | None:
    value = _read_attr(obj, name)
    if type(value) is str:
        cleaned = value.strip()
        return cleaned if cleaned else None
    return None


def _safe_advisory_exception_name(exc: BaseException) -> str:
    if isinstance(exc, StructuredReviewExpired):
        return 'StructuredReviewExpired'
    if isinstance(exc, UnicodeError):
        return 'UnicodeError'
    label = safe_exception_name(exc)
    if label != 'UnknownError':
        return label
    if isinstance(exc, ConnectionError):
        return 'ConnectionError'
    if isinstance(exc, OSError):
        return 'OSError'
    return 'UnknownError'


def format_advisory_error(exc: BaseException) -> str:
    """Synthesize a bounded, readable advisor failure label without reflecting untrusted text."""
    if isinstance(exc, ValidationError):
        return format_advisory_validation_error(exc)

    if isinstance(exc, VisualResponseError):
        reason = _read_str_attr(exc, 'reason_code')
        label = _TOOL_RESPONSE_REASON_LABELS.get(reason or '', 'invalid tool response')
        return f'VisualResponseError: {label}'

    if isinstance(exc, VisualStreamError):
        http_status = _read_bounded_int(exc, 'http_status', lo=_MIN_HTTP_STATUS, hi=_MAX_HTTP_STATUS)
        if http_status is not None:
            return f'VisualStreamError: stream interrupted (HTTP {http_status})'
        return 'VisualStreamError: stream interrupted before completed response'

    if isinstance(exc, VisualRequestError):
        reason = _read_str_attr(exc, 'reason_code')
        provider_code = _read_str_attr(exc, 'provider_code')
        http_status = _read_bounded_int(exc, 'http_status', lo=_MIN_HTTP_STATUS, hi=_MAX_HTTP_STATUS)
        is_schema = reason == 'invalid_tool_schema' or (
            provider_code is not None
            and provider_code.lower() == 'invalid_function_parameters'
            and http_status in (None, 400)
        )
        if is_schema:
            if http_status is not None:
                return f'VisualRequestError: provider rejected tool schema (invalid_tool_schema, HTTP {http_status})'
            return 'VisualRequestError: provider rejected tool schema (invalid_tool_schema)'
        if http_status is not None:
            return f'VisualRequestError: provider request failed (HTTP {http_status})'
        if reason == 'provider_http_error':
            return 'VisualRequestError: provider HTTP error'
        return 'VisualRequestError: provider request failed'

    if isinstance(exc, VisualPreflightError):
        reason = _read_str_attr(exc, 'reason_code')
        label = _PREFLIGHT_REASON_LABELS.get(reason or '', 'request preflight failed')
        return f'ProviderConfigError: {label}'

    if isinstance(exc, ProviderConfigError):
        return 'ProviderConfigError: provider configuration invalid'

    if isinstance(exc, ProviderHttpError):
        name = 'OpenAIHttpError' if isinstance(exc, OpenAIHttpError) else 'ProviderHttpError'
        status_code = _read_bounded_int(exc, 'status_code', lo=_MIN_HTTP_STATUS, hi=_MAX_HTTP_STATUS)
        if isinstance(exc, OpenAIHttpError):
            pcode = _read_str_attr(exc, 'provider_code')
            if pcode is not None and pcode.lower() == 'invalid_function_parameters' and status_code in (None, 400):
                if status_code is not None:
                    return f'{name}: provider rejected tool schema (invalid_tool_schema, HTTP {status_code})'
                return f'{name}: provider rejected tool schema (invalid_tool_schema)'
        if status_code is not None:
            return f'{name}: HTTP {status_code}'
        return f'{name}: provider HTTP error'

    if isinstance(exc, CurlTransportTimeout):
        phase = _read_str_attr(exc, 'phase')
        phase_label = _TIMEOUT_PHASE_LABELS.get(phase) if phase is not None else None
        if phase_label is not None:
            return f'CurlTransportTimeout: transport timeout ({phase_label})'
        return 'CurlTransportTimeout: transport timeout'

    if isinstance(exc, CurlHttpError):
        status_code = _read_bounded_int(exc, 'status_code', lo=_MIN_HTTP_STATUS, hi=_MAX_HTTP_STATUS)
        if status_code is not None:
            return f'CurlHttpError: HTTP {status_code}'
        return 'CurlHttpError: HTTP error'

    if isinstance(exc, CurlTransportError):
        name = 'CurlNetworkError' if isinstance(exc, CurlNetworkError) else 'CurlTransportError'
        code = _read_bounded_int(exc, 'curl_exit_code', lo=_MIN_CURL_EXIT, hi=_MAX_CURL_EXIT)
        return f'{name} curl={code}' if code is not None else name

    if isinstance(exc, OpenAIResponseIncompleteError):
        return 'OpenAIResponseIncompleteError'

    if isinstance(exc, OpenAITransportError):
        return 'OpenAITransportError'

    return _safe_advisory_exception_name(exc)
