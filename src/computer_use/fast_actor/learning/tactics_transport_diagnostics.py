"""Sanitized transport, preflight, HTTP, and tool-response error classification for TacticalActor."""
from __future__ import annotations

import inspect
import json
import re
from typing import Any

from src.providers.curl_types import CurlHttpError, CurlTransportError, CurlTransportTimeout
from src.providers.openai_transport_errors import OpenAIResponseIncompleteError, OpenAITransportError
from src.providers.provider_errors import ProviderConfigError, ProviderHttpError, ProviderTransportError
from ..structured_review_trace import safe_exception_name
from ..vision_response import (
    VisualPreflightError,
    VisualRequestError,
    VisualResponseError,
    VisualStreamError,
    valid_curl_exit_code,
)

_ANCHORED_HTTP_RE = re.compile(r'^(?:Responses|ChatCompletions) [A-Za-z0-9_]+ (?:request )?failed \(HTTP (\d{3})\)(?::|\.)')
_ANCHORED_INVALID_SCHEMA_RE = re.compile(r'^Responses [A-Za-z0-9_]+ rejected tool schema \(invalid_function_parameters\)\.$')
_ANCHORED_WRONG_TOOL_RE = re.compile(r'^Expected [A-Za-z0-9_]+ tool call, got ')
_PROVIDER_UNAVAILABLE_RE = re.compile(r"^Provider '[^']+' is unavailable\.$")

_ALLOWED_TOOL_RESPONSE_REASONS: dict[str, str] = {
    k: k for k in ('wrong_or_missing_tool_call', 'incomplete_tool_call', 'empty_tool_arguments', 'invalid_tool_response')
}
_ALLOWED_PREFLIGHT_REASONS: dict[str, str] = {
    k: k for k in ('credential_error', 'request_preflight_error', 'provider_config_error')
}
_ALLOWED_REQUEST_REASONS: dict[str, str] = {
    k: k for k in ('invalid_tool_schema', 'provider_http_error', 'rate_limited', 'provider_overloaded', 'request_error', 'stream_error')
}
_ALLOWED_TIMEOUT_PHASES: dict[str, str] = {
    k: k for k in ('upload', 'first_byte', 'stream_idle', 'request')
}


def _canonical_enum(value: Any, allowed: dict[str, str]) -> str | None:
    """Accept ONLY exact built-in str instances (never str subclasses) and return the canonical literal."""
    if type(value) is not str:
        return None
    return allowed.get(value)


def _exact_lower_str(value: Any) -> str:
    return value.strip().lower() if type(value) is str else ''


def _valid_http_status(value: Any) -> int | None:
    return value if type(value) is int and 100 <= value <= 599 else None


def _safe_getattr(obj: Any, name: str, default: Any = None) -> tuple[Any, Exception | None]:
    try:
        inspect.getattr_static(obj, name)
    except AttributeError:
        declared = False
    else:
        declared = True
    try:
        return getattr(obj, name), None
    except AttributeError as exc:
        if declared:
            return default, exc
        return default, None
    except Exception as exc:
        return default, exc


def _safe_str(exc: Exception) -> str:
    try:
        return str(exc)
    except Exception:
        return ''


def _attach_metadata_error(out: dict[str, Any], meta_error: tuple[str, Exception] | None) -> dict[str, Any]:
    if meta_error is not None:
        field_name, err = meta_error
        out['metadata_error'] = {'field': field_name, 'error_type': safe_exception_name(err)}
    return out


def _extract_visual_request_facts(
    exc: VisualRequestError,
) -> tuple[int | None, str | None, str, bool, bool, tuple[str, Exception] | None]:
    """Read primary structured fields once each; allow legacy message parsing ONLY when all 3 are cleanly None."""
    raw_status, status_err = _safe_getattr(exc, 'http_status', None)
    raw_code, code_err = _safe_getattr(exc, 'reason_code', None)
    raw_pcode, pcode_err = _safe_getattr(exc, 'provider_code', None)
    meta_err = (
        ('http_status', status_err) if status_err is not None
        else ('reason_code', code_err) if code_err is not None
        else ('provider_code', pcode_err) if pcode_err is not None
        else None
    )
    status = _valid_http_status(raw_status) if status_err is None else None
    reason_provided = code_err is not None or raw_code is not None
    code = _canonical_enum(raw_code, _ALLOWED_REQUEST_REASONS) if code_err is None else None
    pcode_norm = _exact_lower_str(raw_pcode) if pcode_err is None else ''
    pure_legacy = (
        meta_err is None
        and raw_status is None
        and raw_code is None
        and raw_pcode is None
    )
    if status is None and pure_legacy:
        match = _ANCHORED_HTTP_RE.match(_safe_str(exc))
        if match:
            status = _valid_http_status(int(match.group(1)))
    return status, code, pcode_norm, pure_legacy, reason_provided, meta_err


def _extract_provider_http_facts(
    exc: ProviderHttpError,
) -> tuple[int | None, str, tuple[str, Exception] | None]:
    from_ws, origin_err = _safe_getattr(exc, '_from_ws_event', False)
    if origin_err is not None:
        return None, '', ('_from_ws_event', origin_err)
    if from_ws is True:
        raw_status, status_err = _safe_getattr(exc, '_explicit_http_status', None)
        raw_code, code_err = _safe_getattr(exc, '_explicit_error_code', None)
    elif from_ws is False:
        hs_pair, _ = _safe_getattr(exc, '_ws_handshake_status', None)
        if type(hs_pair) is tuple and len(hs_pair) == 2:
            raw_status, status_err = hs_pair
        else:
            raw_status, status_err = _safe_getattr(exc, 'status_code', None)
        raw_code, code_err = _safe_getattr(exc, 'provider_code', '')
    else:
        return None, '', None
    status = _valid_http_status(raw_status) if status_err is None else None
    code = _exact_lower_str(raw_code) if code_err is None else ''
    meta_err = (
        ('http_status', status_err) if status_err is not None
        else ('provider_code', code_err) if code_err is not None
        else None
    )
    return status, code, meta_err


def _known_provider_code_reason(provider_code: str) -> str | None:
    if provider_code == 'rate_limit_exceeded':
        return 'rate_limited'
    if provider_code == 'server_is_overloaded':
        return 'provider_overloaded'
    return None


def error_label_from_failure(failure: dict[str, Any], exc: Exception) -> str:
    """Derive a bounded, non-leaking error label from a verified failure dict without re-reading exc."""
    raw_label = failure.get('error_type')
    label = raw_label if type(raw_label) is str else safe_exception_name(exc)
    status = _valid_http_status(failure.get('http_status'))
    if status is not None:
        return f'{label} HTTP {status}'
    curl_code = valid_curl_exit_code(failure.get('curl_exit_code'))
    if curl_code is not None:
        return f'{label} curl={curl_code}'
    if isinstance(exc, CurlTransportTimeout):
        raw_code, _ = _safe_getattr(exc, 'curl_exit_code', None)
        code = valid_curl_exit_code(raw_code)
        if code is not None:
            return f'{label} curl={code}'
    return label


def sanitize_error_label(exc: Exception) -> str:
    """Produce a bounded, non-leaking error label for TacticalActor event['error']."""
    if isinstance(exc, VisualResponseError):
        return 'VisualResponseError'
    if isinstance(exc, VisualStreamError):
        status, _, _, _, _, _ = _extract_visual_request_facts(exc)
        return f'VisualStreamError HTTP {status}' if status is not None else 'VisualStreamError'
    if isinstance(exc, VisualRequestError):
        status, _, _, _, _, _ = _extract_visual_request_facts(exc)
        return f'VisualRequestError HTTP {status}' if status is not None else 'VisualRequestError'
    label = safe_exception_name(exc)
    if isinstance(exc, ProviderHttpError):
        status, _, _ = _extract_provider_http_facts(exc)
        return f'{label} HTTP {status}' if status is not None else label
    if isinstance(exc, CurlHttpError):
        raw_status, _ = _safe_getattr(exc, 'status_code', None)
        status = _valid_http_status(raw_status)
        return f'CurlHttpError HTTP {status}' if status is not None else 'CurlHttpError'
    if isinstance(exc, CurlTransportError):
        raw_code, _ = _safe_getattr(exc, 'curl_exit_code', None)
        code = valid_curl_exit_code(raw_code)
        if code is not None:
            return f'{label} curl={code}'
    return label


def consume_client_close_error(client: Any) -> Exception | None:
    """Lookup and invoke optional client.consume_close_error at most once, supporting __getattr__ proxies."""
    try:
        inspect.getattr_static(client, 'consume_close_error')
    except AttributeError:
        declared = False
    else:
        declared = True
    try:
        consumer = getattr(client, 'consume_close_error')
    except AttributeError as exc:
        return exc if declared else None
    except Exception as exc:
        return exc
    if not callable(consumer):
        return TypeError('consume_close_error is not callable')
    try:
        err = consumer()
    except Exception as exc:
        return exc
    if err is None:
        return None
    if isinstance(err, Exception):
        return err
    return TypeError('consume_close_error returned invalid value')


def classify_stage_error(stage: str, reason: str, exc: Exception) -> dict[str, Any]:
    """Build sanitized failure payload for setup, retry_prompt, client_close, or unexpected stages."""
    return {'stage': stage, 'error_type': safe_exception_name(exc), 'reason': reason}


def classify_tool_response_error(exc: VisualResponseError) -> dict[str, Any]:
    """Classify a VisualResponseError from trusted canonical built-in str metadata or anchored prefixes."""
    raw_code, meta_err = _safe_getattr(exc, 'reason_code', None)
    code = _canonical_enum(raw_code, _ALLOWED_TOOL_RESPONSE_REASONS) if meta_err is None else None
    if code is not None:
        reason = code
    else:
        msg = _safe_str(exc)
        if msg.startswith(('Expected exactly one ', 'Expected function ')) or _ANCHORED_WRONG_TOOL_RE.match(msg):
            reason = 'wrong_or_missing_tool_call'
        elif msg.startswith('Expected a completed ') or msg.endswith(' request did not complete (response.incomplete).'):
            reason = 'incomplete_tool_call'
        elif msg.startswith('Expected non-empty '):
            reason = 'empty_tool_arguments'
        else:
            reason = 'invalid_tool_response'
    out = {'stage': 'tool_response', 'error_type': 'VisualResponseError', 'reason': reason}
    return _attach_metadata_error(out, ('reason_code', meta_err) if meta_err is not None else None)


def classify_request_error(exc: Exception) -> dict[str, Any]:
    """Classify preflight, transport, and provider errors by trusted type and structure only."""
    if isinstance(exc, VisualResponseError):
        return classify_tool_response_error(exc)
    if isinstance(exc, VisualPreflightError):
        raw_reason, meta_err = _safe_getattr(exc, 'reason_code', None)
        canonical = _canonical_enum(raw_reason, _ALLOWED_PREFLIGHT_REASONS) if meta_err is None else None
        reason = canonical if canonical is not None else 'request_preflight_error'
        out: dict[str, Any] = {'stage': 'request_preflight', 'error_type': 'ProviderConfigError', 'reason': reason}
        return _attach_metadata_error(out, ('reason_code', meta_err) if meta_err is not None else None)
    if isinstance(exc, ProviderConfigError):
        return {'stage': 'request_preflight', 'error_type': 'ProviderConfigError', 'reason': 'provider_config_error'}
    if isinstance(exc, VisualStreamError):
        status, code, pcode_norm, _, _, meta_err = _extract_visual_request_facts(exc)
        if status is not None:
            reason = 'provider_http_error'
        elif code in ('rate_limited', 'provider_overloaded'):
            reason = code
        else:
            reason = _known_provider_code_reason(pcode_norm) or 'stream_error'
        out = {'stage': 'request', 'error_type': 'VisualStreamError', 'reason': reason}
        if status is not None:
            out['http_status'] = status
        return _attach_metadata_error(out, meta_err)
    if isinstance(exc, VisualRequestError):
        status, code, pcode_norm, pure_legacy, reason_provided, meta_err = _extract_visual_request_facts(exc)
        if (code == 'invalid_tool_schema' and (status is None or status == 400)) or (
            not reason_provided
            and (
                (pcode_norm == 'invalid_function_parameters' and (status is None or status == 400))
                or (pure_legacy and status is None and _ANCHORED_INVALID_SCHEMA_RE.match(_safe_str(exc)))
            )
        ):
            reason = 'invalid_tool_schema'
        elif code == 'provider_http_error' or status is not None:
            reason = 'provider_http_error'
        elif code in ('rate_limited', 'provider_overloaded'):
            reason = code
        else:
            reason = _known_provider_code_reason(pcode_norm) or 'request_error'
        out = {'stage': 'request', 'error_type': 'VisualRequestError', 'reason': reason}
        if status is not None:
            out['http_status'] = status
        return _attach_metadata_error(out, meta_err)
    if isinstance(exc, ProviderHttpError):
        status, provider_code, meta_err = _extract_provider_http_facts(exc)
        if provider_code == 'invalid_function_parameters' and (status is None or status == 400):
            reason = 'invalid_tool_schema'
        elif status is not None:
            reason = 'provider_http_error'
        else:
            reason = _known_provider_code_reason(provider_code) or 'request_error'
        out = {'stage': 'request', 'error_type': safe_exception_name(exc), 'reason': reason}
        if status is not None:
            out['http_status'] = status
        return _attach_metadata_error(out, meta_err)
    if isinstance(exc, CurlTransportTimeout):
        out = {'stage': 'request', 'error_type': 'CurlTransportTimeout', 'reason': 'transport_timeout'}
        raw_phase, phase_err = _safe_getattr(exc, 'phase', None)
        phase = _canonical_enum(raw_phase, _ALLOWED_TIMEOUT_PHASES) if phase_err is None else None
        if phase is not None:
            out['timeout_phase'] = phase
        return _attach_metadata_error(out, ('timeout_phase', phase_err) if phase_err is not None else None)
    if isinstance(exc, CurlHttpError):
        out = {'stage': 'request', 'error_type': 'CurlHttpError', 'reason': 'provider_http_error'}
        raw_status, status_err = _safe_getattr(exc, 'status_code', None)
        status = _valid_http_status(raw_status)
        if status is not None:
            out['http_status'] = status
        return _attach_metadata_error(out, ('http_status', status_err) if status_err is not None else None)
    if isinstance(exc, CurlTransportError):
        out = {'stage': 'request', 'error_type': safe_exception_name(exc), 'reason': 'transport_error'}
        raw_code, code_err = _safe_getattr(exc, 'curl_exit_code', None)
        code = valid_curl_exit_code(raw_code)
        if code is not None:
            out['curl_exit_code'] = code
        return _attach_metadata_error(out, ('curl_exit_code', code_err) if code_err is not None else None)
    if isinstance(exc, OpenAIResponseIncompleteError):
        return {'stage': 'tool_response', 'error_type': 'OpenAIResponseIncompleteError', 'reason': 'incomplete_tool_call'}
    if isinstance(exc, (OpenAITransportError, ProviderTransportError)):
        return {'stage': 'request', 'error_type': safe_exception_name(exc), 'reason': 'transport_error'}
    if isinstance(exc, TimeoutError):
        return {'stage': 'request', 'error_type': 'TimeoutError', 'reason': 'transport_timeout'}
    if type(exc) is RuntimeError and _PROVIDER_UNAVAILABLE_RE.match(_safe_str(exc)):
        return {'stage': 'request', 'error_type': 'RuntimeError', 'reason': 'provider_unavailable'}
    if isinstance(exc, json.JSONDecodeError):
        return {'stage': 'request', 'error_type': 'JSONDecodeError', 'reason': 'malformed_stream_payload'}
    return {'stage': 'request', 'error_type': safe_exception_name(exc), 'reason': 'request_error'}
