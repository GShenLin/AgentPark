"""Bounded, trusted-source error synthesis for independent goal verification.

Every diagnostic string is constructed strictly from closed-set reason labels,
allowlisted contract schema paths, trusted source_id tokens, explicit structured
exception attributes, and bounded counts. Model-supplied unknown keys, wrong tool
names, cited source values, raw provider responses, credentials, filesystem paths,
image payloads, drafts, foreign exception properties, and unvetted exception
messages are never reflected.
"""
from __future__ import annotations

from collections.abc import Sequence
import json
from typing import Any

from pydantic import ValidationError

from src.providers.curl_types import CurlHttpError, CurlTransportError, CurlTransportTimeout
from src.providers.openai_transport_errors import OpenAIHttpError, OpenAITransportError
from src.providers.provider_errors import ProviderHttpError, ProviderTransportError
from src.runtime_cancellation import CancellationRequested
from ..structured_review_trace import StructuredReviewExpired, safe_exception_name as _base_safe_exception_name
from ..vision_response import VisualPreflightError, VisualRequestError, VisualResponseError, VisualStreamError
from .goal_grounding_errors import (
    build_cited_sources_grounding_message,
    format_evidence_error,
    format_grounding_value_error,
    is_safe_source_id,
)
from .goal_schema_errors import (
    MAX_VERIFICATION_ERROR_CHARS,
    format_validation_error,
    truncate_clean,
)

__all__ = [
    'MAX_VERIFICATION_ERROR_CHARS',
    'append_close_error_note',
    'build_cited_sources_grounding_message',
    'format_close_errors',
    'format_evidence_error',
    'format_verification_error',
    'is_safe_source_id',
]

_NON_DEFAULT_STAGES = frozenset({'study_read', 'study_save', 'study_close', 'verifier_init', 'verifier_close'})
_CLOSE_STAGES = frozenset({'study_close', 'verifier_close'})
_VALID_TIMEOUT_PHASES: dict[str, str] = {
    'upload': 'upload',
    'first_byte': 'first_byte',
    'stream_idle': 'stream_idle',
    'request': 'request',
}

_TOOL_RESPONSE_REASON_LABELS: dict[str, str] = {
    'wrong_or_missing_tool_call': 'unexpected or missing tool call',
    'empty_tool_arguments': 'empty tool arguments',
    'incomplete_tool_call': 'incomplete or truncated tool call',
    'missing_choices': 'response missing choices',
    'invalid_tool_response': 'invalid tool response',
}


def _safe_http_status(exc: BaseException, attr: str) -> int | None:
    try:
        val = getattr(exc, attr, None)
    except Exception:
        return None
    return val if type(val) is int and 100 <= val <= 599 else None


def _safe_attr_str(exc: BaseException, attr: str) -> str | None:
    """Read an attribute only when it is an exact built-in str (never invoking subclass overrides)."""
    try:
        val = getattr(exc, attr, None)
    except Exception:
        return None
    return val if type(val) is str else None


def _safe_exc_text(exc: BaseException) -> str | None:
    try:
        text = str(exc)
    except Exception:
        return None
    return text if type(text) is str else None


def _safe_curl_exit_code(exc: CurlTransportError) -> int | None:
    try:
        code = exc.curl_exit_code
    except Exception:
        return None
    return code if type(code) is int and 1 <= code <= 999 else None


def _classify_tool_response_reason(exc: VisualResponseError) -> str:
    """Use only explicit structured reason_code; never guess from untrusted exception text."""
    code = _safe_attr_str(exc, 'reason_code')
    if code is not None and code in _TOOL_RESPONSE_REASON_LABELS:
        return code
    return 'invalid_tool_response'


def _safe_exception_name(exc: BaseException) -> str:
    from .goal_contracts import EvidenceValidationError

    if isinstance(exc, EvidenceValidationError):
        return 'EvidenceValidationError'
    if isinstance(exc, VisualPreflightError):
        return 'VisualPreflightError'
    if isinstance(exc, OpenAIHttpError):
        return 'OpenAIHttpError'
    if isinstance(exc, ProviderHttpError):
        return 'ProviderHttpError'
    if isinstance(exc, StructuredReviewExpired):
        return 'StructuredReviewExpired'
    if isinstance(exc, UnicodeError):
        return 'UnicodeError'
    label = _base_safe_exception_name(exc)
    if label != 'UnknownError':
        return label
    if isinstance(exc, ConnectionError):
        return 'ConnectionError'
    if isinstance(exc, OSError):
        return 'OSError'
    return 'UnknownError'


def format_close_errors(close_errors: Sequence[tuple[str, Exception]]) -> str:
    """Synthesize a bounded, closed-set diagnostic for secondary client close failures."""
    parts: list[str] = []
    for close_stage, close_exc in close_errors:
        stage_label = close_stage if (type(close_stage) is str and close_stage in _CLOSE_STAGES) else 'verifier_close'
        parts.append(f'{stage_label}: {_safe_exception_name(close_exc)}')
    return ', '.join(dict.fromkeys(parts))


def append_close_error_note(primary: str, close_errors: Sequence[tuple[str, Exception]]) -> str:
    """Preserve the primary failure diagnostic while explicitly surfacing secondary close failures."""
    note = format_close_errors(close_errors)
    if not note:
        return truncate_clean(primary, MAX_VERIFICATION_ERROR_CHARS)
    suffix = f'; close failed ({note})'
    budget = MAX_VERIFICATION_ERROR_CHARS - len(suffix)
    if budget <= 24:
        return truncate_clean(f'{primary}{suffix}', MAX_VERIFICATION_ERROR_CHARS)
    return f'{truncate_clean(primary, budget)}{suffix}'


def _apply_stage(stage: str | None, text: str) -> str:
    if type(stage) is str and stage in _NON_DEFAULT_STAGES:
        return truncate_clean(f'{stage}: {text}', MAX_VERIFICATION_ERROR_CHARS)
    return truncate_clean(text, MAX_VERIFICATION_ERROR_CHARS)


def _format_provider_http_error(exc: ProviderHttpError) -> str:
    safe_name = _safe_exception_name(exc)
    try:
        from_ws_event = getattr(exc, '_from_ws_event', False) is True
    except Exception:
        from_ws_event = False
    if from_ws_event:
        valid_status = _safe_http_status(exc, '_explicit_http_status')
        raw_code = _safe_attr_str(exc, '_explicit_error_code')
    else:
        valid_status = _safe_http_status(exc, 'status_code')
        raw_code = _safe_attr_str(exc, 'provider_code')
    explicit_code = raw_code.strip().lower() if raw_code else ''
    if explicit_code == 'invalid_function_parameters' and (valid_status is None or valid_status == 400):
        suffix = f' (invalid_tool_schema, HTTP {valid_status})' if valid_status is not None else ' (invalid_tool_schema)'
        return f'{safe_name}: provider rejected tool schema{suffix}'
    if valid_status is not None:
        return f'{safe_name}: provider request failed (HTTP {valid_status})'
    return f'{safe_name}: provider request failed'


def format_verification_error(
    exc: Exception,
    *,
    stage: str | None = None,
    schema: dict[str, Any] | None = None,
    allowed_sources: Sequence[str] | None = None,
    final_source_id: str | None = None,
) -> str:
    """Synthesize a bounded, readable goal-verification error without echoing untrusted text."""
    from .goal_contracts import EvidenceValidationError

    if isinstance(exc, ValidationError):
        return _apply_stage(stage, format_validation_error(exc, schema=schema))

    if isinstance(exc, VisualPreflightError):
        return _apply_stage(stage, 'VisualPreflightError: verifier request preflight failed')

    if isinstance(exc, VisualResponseError):
        reason = _classify_tool_response_reason(exc)
        return _apply_stage(stage, f'VisualResponseError: {_TOOL_RESPONSE_REASON_LABELS[reason]}')

    if isinstance(exc, VisualStreamError):
        valid_status = _safe_http_status(exc, 'http_status')
        if valid_status is not None:
            return _apply_stage(stage, f'VisualStreamError: stream failed (HTTP {valid_status})')
        return _apply_stage(stage, 'VisualStreamError: stream interrupted before completed response')

    if isinstance(exc, VisualRequestError):
        reason_code = _safe_attr_str(exc, 'reason_code')
        provider_code = _safe_attr_str(exc, 'provider_code')
        valid_status = _safe_http_status(exc, 'http_status')
        is_schema = (
            reason_code == 'invalid_tool_schema'
            or (
                valid_status == 400
                and provider_code is not None
                and provider_code.strip().lower() == 'invalid_function_parameters'
            )
        )
        if is_schema:
            suffix = f' (invalid_tool_schema, HTTP {valid_status})' if valid_status is not None else ' (invalid_tool_schema)'
            return _apply_stage(stage, f'VisualRequestError: provider rejected tool schema{suffix}')
        if valid_status is not None:
            return _apply_stage(stage, f'VisualRequestError: provider request failed (HTTP {valid_status})')
        return _apply_stage(stage, 'VisualRequestError: provider request failed')

    if isinstance(exc, ProviderHttpError):
        return _apply_stage(stage, _format_provider_http_error(exc))

    if isinstance(exc, CancellationRequested):
        return _apply_stage(stage, 'CancellationRequested: goal verification cancelled')

    if isinstance(exc, StructuredReviewExpired):
        return _apply_stage(stage, 'StructuredReviewExpired: goal verification timed out')

    if isinstance(exc, TimeoutError):
        return _apply_stage(stage, 'TimeoutError: verification timed out')

    if isinstance(exc, CurlTransportError):
        safe_name = _safe_exception_name(exc)
        if isinstance(exc, CurlTransportTimeout):
            raw_phase = _safe_attr_str(exc, 'phase')
            phase = _VALID_TIMEOUT_PHASES.get(raw_phase) if raw_phase is not None else None
            if phase is not None:
                return _apply_stage(stage, f'{safe_name}: transport timeout ({phase})')
            return _apply_stage(stage, f'{safe_name}: transport timeout')
        if isinstance(exc, CurlHttpError):
            code = _safe_http_status(exc, 'status_code')
            if code is not None:
                return _apply_stage(stage, f'{safe_name}: HTTP {code}')
        curl_code = _safe_curl_exit_code(exc)
        if curl_code is not None:
            if curl_code == 28:
                return _apply_stage(stage, f'{safe_name}: transport timeout (curl={curl_code})')
            return _apply_stage(stage, f'{safe_name}: transport failed (curl={curl_code})')
        return _apply_stage(stage, f'{safe_name}: transport failed')

    if isinstance(exc, (OpenAITransportError, ProviderTransportError)):
        return _apply_stage(stage, f'{_safe_exception_name(exc)}: transport failed')

    if isinstance(exc, EvidenceValidationError):
        return _apply_stage(
            stage,
            format_evidence_error(
                _safe_exc_text(exc),
                fallback='EvidenceValidationError: visual evidence failed validation.',
            ),
        )

    if isinstance(exc, json.JSONDecodeError):
        return _apply_stage(stage, 'JSONDecodeError: invalid JSON response')

    if isinstance(exc, UnicodeError):
        return _apply_stage(stage, 'UnicodeError: text encoding failed')

    if isinstance(exc, ValueError):
        grounding = format_grounding_value_error(
            exc,
            allowed_sources=allowed_sources,
            final_source_id=final_source_id,
        )
        if grounding is not None:
            return _apply_stage(stage, grounding)
        return _apply_stage(stage, 'ValueError: goal verification validation failed')

    if isinstance(exc, TypeError):
        return _apply_stage(stage, 'TypeError: invalid goal verification value type')

    if isinstance(exc, ConnectionError):
        return _apply_stage(stage, 'ConnectionError: transport failed')

    if isinstance(exc, OSError):
        return _apply_stage(stage, 'OSError: I/O error during goal verification')

    if isinstance(exc, RuntimeError):
        return _apply_stage(stage, 'RuntimeError: verifier runtime failure')

    return _apply_stage(stage, f'{_safe_exception_name(exc)}: unexpected verification error')
