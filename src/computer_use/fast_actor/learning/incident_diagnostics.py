"""Bounded, closed-set failure tracking and diagnosis for asynchronous incident reviews."""
from __future__ import annotations

from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

from pydantic import ValidationError

from src.providers.curl_types import CurlTransportError
from src.providers.openai_transport_errors import OpenAITransportError
from src.providers.provider_errors import ProviderHttpError, ProviderTransportError
from src.runtime_cancellation import CancellationRequested
from ..structured_review_trace import safe_exception_name
from ..vision_response import VisualRequestError, VisualResponseError, VisualStreamError
from .incident_schema_issues import bound_issues, extract_validation_issues
from .incident_transport_codes import (
    TransportCodes,
    close_review_client,
    extract_transport_codes,
    format_incident_error_label,
)

_VALID_PHASES = frozenset({
    'prepare',
    'client_init',
    'review_prepare',
    'review_request',
    'evidence_check',
    'client_close',
    'learning',
})

_EXTRA_EXACT_SAFE_EXCEPTIONS: dict[type[BaseException], str] = {
    AttributeError: 'AttributeError',
    LookupError: 'LookupError',
    IndexError: 'IndexError',
}

_BUILTIN_FALLBACK_NAMES: dict[type[BaseException], str] = {
    ValidationError: 'ValidationError',
    CancellationRequested: 'CancellationRequested',
    ValueError: 'ValueError',
    TypeError: 'TypeError',
    KeyError: 'KeyError',
    RuntimeError: 'RuntimeError',
    AttributeError: 'AttributeError',
    LookupError: 'LookupError',
    IndexError: 'IndexError',
    TimeoutError: 'TimeoutError',
    ConnectionError: 'ConnectionError',
    OSError: 'OSError',
    RecursionError: 'RecursionError',
    MemoryError: 'MemoryError',
}


def _fallback_closed_name(exc: BaseException) -> str:
    """Dependency-free closed-set fallback name when safe_exception_name itself fails."""
    return _BUILTIN_FALLBACK_NAMES.get(type(exc), 'UnknownError')


def safe_incident_exception_name(exc: BaseException) -> str:
    """Return a closed-set exception name delegating directly to structured_review_trace.safe_exception_name."""
    exact = _EXTRA_EXACT_SAFE_EXCEPTIONS.get(type(exc))
    if exact is not None:
        return exact
    return safe_exception_name(exc)


def _resolve_exception_name(exc: BaseException) -> tuple[str, str | None]:
    """Resolve a closed-set exception name without raising if safe_exception_name fails."""
    try:
        return safe_incident_exception_name(exc), None
    except Exception as name_exc:
        return _fallback_closed_name(exc), _fallback_closed_name(name_exc)


@dataclass
class IncidentFailureTracker:
    """Tracks execution phase, proven evidence rejections, and secondary close/diagnostic errors."""

    phase: str = 'prepare'
    substage: str | None = None
    check_exc: BaseException | None = None
    proven_rejection_exc: ValueError | None = None
    proven_rejection_items: tuple[tuple[str, str], ...] = ()
    diagnostic_error_exc: BaseException | None = None
    diagnostic_error_type: str | None = None
    close_error_exc: BaseException | None = None
    close_error_type: str | None = None

    def mark_phase(self, phase: str, *, substage: str | None = None) -> None:
        self.phase = phase if phase in _VALID_PHASES else 'prepare'
        self.substage = substage

    def record_check_exception(self, exc: BaseException) -> None:
        self.check_exc = exc

    def note_diagnostic_error(self, primary_exc: BaseException, diag_exc: BaseException) -> None:
        name, _ = _resolve_exception_name(diag_exc)
        self.diagnostic_error_exc = primary_exc
        self.diagnostic_error_type = name

    def record_close_error(self, primary_exc: BaseException, close_exc: BaseException) -> None:
        name, _ = _resolve_exception_name(close_exc)
        self.close_error_exc = primary_exc
        self.close_error_type = name

    def close_error_for(self, exc: BaseException) -> str | None:
        if self.close_error_exc is exc and self.close_error_type:
            return self.close_error_type
        return None

    def record_proven_evidence_rejection(
        self,
        exc: ValueError,
        raw_items: Sequence[tuple[str, str]],
    ) -> None:
        """Record proven rejection items at the raise site; defer bounding until terminal failure."""
        if not raw_items:
            return
        self.proven_rejection_exc = exc
        self.proven_rejection_items = tuple((str(path), str(kind)) for path, kind in raw_items)


def notify_proven_evidence_rejection(
    tracker: IncidentFailureTracker | None,
    exc: ValueError,
    raw_items: Sequence[tuple[str, str]],
) -> None:
    """Boundary guard isolating rejection recording from validation exception propagation."""
    if tracker is None or not raw_items:
        return
    tracker.proven_rejection_exc = exc
    tracker.proven_rejection_items = ()
    try:
        tracker.record_proven_evidence_rejection(exc, raw_items)
    except Exception as diag_exc:
        tracker.note_diagnostic_error(exc, diag_exc)


_ACTIVE_TRACKER: ContextVar[IncidentFailureTracker | None] = ContextVar(
    'incident_failure_tracker',
    default=None,
)


def current_failure_tracker() -> IncidentFailureTracker | None:
    return _ACTIVE_TRACKER.get()


@contextmanager
def active_failure_tracker(tracker: IncidentFailureTracker) -> Iterator[IncidentFailureTracker]:
    token = _ACTIVE_TRACKER.set(tracker)
    try:
        yield tracker
    finally:
        _ACTIVE_TRACKER.reset(token)


def _classify_non_schema_kind(exc: Exception) -> str:
    if isinstance(exc, VisualResponseError):
        return 'response_error'
    if isinstance(exc, VisualStreamError):
        return 'stream_error'
    if isinstance(exc, (VisualRequestError, ProviderHttpError)):
        return 'request_error'
    if isinstance(exc, (CurlTransportError, OpenAITransportError, ProviderTransportError)):
        return 'transport_error'
    return 'unexpected_error'


def fallback_incident_failure(
    exc: BaseException,
    tracker: IncidentFailureTracker,
    diag_exc: BaseException,
    *,
    resolved_error_type: str | None = None,
    transport_codes: TransportCodes | None = None,
) -> dict[str, Any]:
    """Dependency-free fallback preserving already-confirmed error_type, codes, diagnostic_error, and close_error."""
    stage = 'evidence_check' if tracker.check_exc is exc else tracker.phase
    diag: dict[str, Any] = {
        'stage': stage,
        'kind': 'diagnostic_error',
        'error_type': resolved_error_type if resolved_error_type is not None else _fallback_closed_name(exc),
        'diagnostic_error': _fallback_closed_name(diag_exc),
    }
    if stage == 'learning' and tracker.substage:
        diag['substage'] = tracker.substage
    if transport_codes is not None:
        if transport_codes.http_status is not None:
            diag['http_status'] = transport_codes.http_status
        if transport_codes.curl_exit_code is not None:
            diag['curl_exit_code'] = transport_codes.curl_exit_code
    close_err = tracker.close_error_for(exc)
    if close_err:
        diag['close_error'] = close_err
    return diag


def diagnose_incident_failure(
    exc: Exception,
    tracker: IncidentFailureTracker,
    *,
    schema_provider: Callable[[], dict[str, Any]],
    review_model_name: str,
    transport_codes: TransportCodes | None = None,
    resolved_error_type: str | None = None,
    name_diag_error: str | None = None,
) -> dict[str, Any]:
    """Produce a bounded, closed-set failure diagnostic using already-confirmed primary facts."""
    if resolved_error_type is None:
        error_type, resolved_name_err = _resolve_exception_name(exc)
        if name_diag_error is None:
            name_diag_error = resolved_name_err
    else:
        error_type = resolved_error_type
    close_err = tracker.close_error_for(exc)

    def _finalize(diag: dict[str, Any]) -> dict[str, Any]:
        if name_diag_error and 'diagnostic_error' not in diag:
            diag['diagnostic_error'] = name_diag_error
        if close_err:
            diag['close_error'] = close_err
        return diag

    if tracker.phase == 'learning':
        diag: dict[str, Any] = {'stage': 'learning', 'kind': 'learning_error', 'error_type': error_type}
        if tracker.substage:
            diag['substage'] = tracker.substage
        return _finalize(diag)

    if tracker.proven_rejection_exc is exc:
        diag = {'stage': 'evidence_check', 'kind': 'evidence_rejected', 'error_type': error_type}
        if tracker.diagnostic_error_exc is exc and tracker.diagnostic_error_type:
            diag['diagnostic_error'] = tracker.diagnostic_error_type
            return _finalize(diag)
        if tracker.proven_rejection_items:
            try:
                issues, error_count, truncated = bound_issues(
                    [(path, kind, None) for path, kind in tracker.proven_rejection_items]
                )
            except Exception as diag_exc:
                diag['diagnostic_error'], _ = _resolve_exception_name(diag_exc)
                return _finalize(diag)
            diag['error_count'] = error_count
            diag['issues'] = issues
            if truncated:
                diag['truncated'] = True
        return _finalize(diag)

    if tracker.check_exc is exc:
        diag = {'stage': 'evidence_check', 'kind': _classify_non_schema_kind(exc), 'error_type': error_type}
        if tracker.diagnostic_error_exc is exc and tracker.diagnostic_error_type:
            diag['diagnostic_error'] = tracker.diagnostic_error_type
        return _finalize(diag)

    if (
        tracker.phase in ('review_request', 'evidence_check')
        and isinstance(exc, ValidationError)
        and exc.title == review_model_name
    ):
        diag = {'stage': 'schema_validation', 'kind': 'validation_error', 'error_type': error_type}
        try:
            all_errors = exc.errors()
        except Exception as diag_exc:
            diag['diagnostic_error'], _ = _resolve_exception_name(diag_exc)
            return _finalize(diag)
        if not isinstance(all_errors, (list, tuple)):
            diag['diagnostic_error'] = 'TypeError'
            return _finalize(diag)
        raw_count = len(all_errors)
        try:
            review_schema = schema_provider()
            issues, error_count, truncated = extract_validation_issues(
                exc,
                review_schema,
                raw_errors=all_errors,
            )
        except Exception as diag_exc:
            diag['diagnostic_error'], _ = _resolve_exception_name(diag_exc)
            diag['error_count'] = raw_count
            return _finalize(diag)
        diag['error_count'] = error_count
        diag['issues'] = issues
        if truncated:
            diag['truncated'] = True
        return _finalize(diag)

    kind = _classify_non_schema_kind(exc)
    codes = (
        transport_codes
        if transport_codes is not None
        else extract_transport_codes(exc, resolve_name=_resolve_exception_name)
    )
    diag = {'stage': tracker.phase, 'kind': kind, 'error_type': error_type}
    if codes.http_status is not None:
        diag['http_status'] = codes.http_status
    if codes.curl_exit_code is not None:
        diag['curl_exit_code'] = codes.curl_exit_code
    if codes.diagnostic_error is not None:
        diag['diagnostic_error'] = codes.diagnostic_error
    return _finalize(diag)


def build_failed_incident_result(
    exc: Exception,
    tracker: IncidentFailureTracker,
    *,
    schema_provider: Callable[[], dict[str, Any]],
    review_model_name: str,
) -> dict[str, Any]:
    """Resolve primary error type and transport codes once, then publish a consistent failed payload."""
    error_type, name_diag_err = _resolve_exception_name(exc)
    try:
        codes = extract_transport_codes(exc, resolve_name=_resolve_exception_name)
    except Exception as code_exc:
        codes = TransportCodes(diagnostic_error=_fallback_closed_name(code_exc))

    try:
        error_label = format_incident_error_label(error_type, codes)
    except Exception as label_exc:
        error_label = error_type
        if name_diag_err is None:
            name_diag_err = _fallback_closed_name(label_exc)

    try:
        failure = diagnose_incident_failure(
            exc,
            tracker,
            schema_provider=schema_provider,
            review_model_name=review_model_name,
            transport_codes=codes,
            resolved_error_type=error_type,
            name_diag_error=name_diag_err,
        )
    except Exception as diag_exc:
        failure = fallback_incident_failure(
            exc,
            tracker,
            diag_exc,
            resolved_error_type=error_type,
            transport_codes=codes,
        )

    return {'status': 'failed', 'error': error_label, 'failure': failure}


__all__ = [
    'IncidentFailureTracker',
    'TransportCodes',
    'active_failure_tracker',
    'build_failed_incident_result',
    'close_review_client',
    'current_failure_tracker',
    'diagnose_incident_failure',
    'extract_transport_codes',
    'fallback_incident_failure',
    'format_incident_error_label',
    'notify_proven_evidence_rejection',
    'safe_incident_exception_name',
]
