"""Thread-safe, sanitized attempt tracing for structured visual reviews."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
import json
from typing import Any, Callable, Iterator, Literal

from pydantic import ValidationError

from src.providers.curl_types import CurlHttpError, CurlNetworkError, CurlTransportError, CurlTransportTimeout
from src.providers.openai_transport_errors import (
    OpenAIHttpError,
    OpenAIResponseIncompleteError,
    OpenAITransportError,
)
from src.providers.provider_errors import (
    ProviderConfigError,
    ProviderHttpError,
    ProviderInputError,
    ProviderProtocolError,
    ProviderTransportError,
)
from src.runtime_cancellation import CancellationRequested, raise_if_cancel_requested
from .vision_response import VisualPreflightError, VisualRequestError, VisualResponseError, VisualStreamError

StructuredReviewOutcome = Literal['running', 'succeeded', 'repaired', 'failed', 'cancelled', 'expired']
AttemptErrorClassifier = Callable[[int, str, Exception], dict[str, Any]]
RetryStopCheck = Callable[[], bool]


class StructuredReviewExpired(Exception):
    """Raised internally when a time-bounded review expires before initiating another retry."""


_EXACT_SAFE_EXCEPTION_NAMES: dict[type[BaseException], str] = {
    ValidationError: 'ValidationError',
    VisualResponseError: 'VisualResponseError',
    VisualStreamError: 'VisualStreamError',
    VisualRequestError: 'VisualRequestError',
    VisualPreflightError: 'ProviderConfigError',
    CurlTransportTimeout: 'CurlTransportTimeout',
    CurlNetworkError: 'CurlNetworkError',
    CurlHttpError: 'CurlHttpError',
    CurlTransportError: 'CurlTransportError',
    OpenAIHttpError: 'OpenAIHttpError',
    OpenAIResponseIncompleteError: 'OpenAIResponseIncompleteError',
    OpenAITransportError: 'OpenAITransportError',
    ProviderHttpError: 'ProviderHttpError',
    ProviderConfigError: 'ProviderConfigError',
    ProviderInputError: 'ProviderInputError',
    ProviderProtocolError: 'ProviderProtocolError',
    ProviderTransportError: 'ProviderTransportError',
    CancellationRequested: 'CancellationRequested',
    json.JSONDecodeError: 'JSONDecodeError',
    ValueError: 'ValueError',
    TypeError: 'TypeError',
    KeyError: 'KeyError',
    LookupError: 'LookupError',
    AttributeError: 'AttributeError',
    RuntimeError: 'RuntimeError',
    TimeoutError: 'TimeoutError',
    ConnectionError: 'ConnectionError',
    OSError: 'OSError',
    RecursionError: 'RecursionError',
    MemoryError: 'MemoryError',
}

_TRUSTED_BASE_EXCEPTION_NAMES: tuple[tuple[type[BaseException], str], ...] = (
    (ValidationError, 'ValidationError'),
    (VisualResponseError, 'VisualResponseError'),
    (VisualStreamError, 'VisualStreamError'),
    (VisualRequestError, 'VisualRequestError'),
    (VisualPreflightError, 'ProviderConfigError'),
    (CurlTransportTimeout, 'CurlTransportTimeout'),
    (CurlNetworkError, 'CurlNetworkError'),
    (CurlHttpError, 'CurlHttpError'),
    (CurlTransportError, 'CurlTransportError'),
    (OpenAIHttpError, 'OpenAIHttpError'),
    (OpenAIResponseIncompleteError, 'OpenAIResponseIncompleteError'),
    (OpenAITransportError, 'OpenAITransportError'),
    (ProviderHttpError, 'ProviderHttpError'),
    (ProviderConfigError, 'ProviderConfigError'),
    (ProviderInputError, 'ProviderInputError'),
    (ProviderProtocolError, 'ProviderProtocolError'),
    (ProviderTransportError, 'ProviderTransportError'),
    (CancellationRequested, 'CancellationRequested'),
    (json.JSONDecodeError, 'JSONDecodeError'),
    (TimeoutError, 'TimeoutError'),
)


def safe_exception_name(exc: BaseException) -> str:
    """Return a closed-set safe exception class name; never echo dynamic or untrusted class names."""
    exact = _EXACT_SAFE_EXCEPTION_NAMES.get(type(exc))
    if exact is not None:
        return exact
    for base, label in _TRUSTED_BASE_EXCEPTION_NAMES:
        if isinstance(exc, base):
            return label
    return 'UnknownError'


def default_attempt_error(attempt: int, stage: str, exc: Exception) -> dict[str, Any]:
    """Minimal sanitized attempt error record when no domain classifier is attached."""
    return {
        'attempt': attempt,
        'stage': stage,
        'error_type': safe_exception_name(exc),
    }


@dataclass
class StructuredReviewTrace:
    """Real attempt and retry telemetry recorded directly by structured_review."""

    name: str
    max_attempts: int
    attempts: int = 0
    retries: int = 0
    outcome: StructuredReviewOutcome = 'running'
    attempt_errors: list[dict[str, Any]] = field(default_factory=list)
    last_stage: str = 'request'

    def check_cancel(self, cancel: Any) -> None:
        try:
            raise_if_cancel_requested(cancel)
        except CancellationRequested:
            self.outcome = 'cancelled'
            raise

    def record_error(
        self,
        attempt: int,
        stage: str,
        exc: Exception,
        classifier: AttemptErrorClassifier | None = None,
    ) -> None:
        self.last_stage = stage
        fn = classifier or default_attempt_error
        try:
            entry = dict(fn(attempt, stage, exc))
        except Exception as meta_exc:
            entry = default_attempt_error(attempt, stage, exc)
            entry['metadata_error'] = {'field': 'classifier', 'error_type': safe_exception_name(meta_exc)}
        entry['attempt'] = attempt
        self.attempt_errors.append(entry)
        slot = _ACTIVE_CAPTURE.get()
        if slot is not None and slot.trace is self:
            slot.remember_error(exc, {k: v for k, v in entry.items() if k != 'attempt'})

    def to_receipt(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            'attempts': self.attempts,
            'max_attempts': self.max_attempts,
            'retries': self.retries,
            'outcome': self.outcome,
        }
        if self.attempt_errors:
            payload['attempt_errors'] = [dict(item) for item in self.attempt_errors]
        return payload


@dataclass
class _TraceCaptureSlot:
    classifier: AttemptErrorClassifier | None
    should_stop_retry: RetryStopCheck | None = None
    trace: StructuredReviewTrace | None = None
    _last_error_exc: Exception | None = field(default=None, repr=False, compare=False)
    _last_failure: dict[str, Any] | None = field(default=None, repr=False, compare=False)

    def remember_error(self, exc: Exception, failure: dict[str, Any]) -> None:
        self._last_error_exc = exc
        self._last_failure = dict(failure)

    def clear_error_ref(self) -> None:
        self._last_error_exc = None
        self._last_failure = None

    def consume_classified_failure(self, exc: Exception) -> dict[str, Any] | None:
        """Return and clear the cached failure strictly for the exact same propagating exception."""
        matched = self._last_error_exc is exc and self._last_failure is not None
        failure = dict(self._last_failure) if matched and self._last_failure is not None else None
        self.clear_error_ref()
        return failure


_ACTIVE_CAPTURE: ContextVar[_TraceCaptureSlot | None] = ContextVar(
    'computer_use_structured_review_trace',
    default=None,
)


@contextmanager
def capture_structured_review_trace(
    classifier: AttemptErrorClassifier | None = None,
    *,
    should_stop_retry: RetryStopCheck | None = None,
) -> Iterator[_TraceCaptureSlot]:
    """Capture real structured_review telemetry in the current thread without changing client signatures."""
    slot = _TraceCaptureSlot(classifier=classifier, should_stop_retry=should_stop_retry)
    token = _ACTIVE_CAPTURE.set(slot)
    try:
        yield slot
    finally:
        _ACTIVE_CAPTURE.reset(token)


def begin_structured_review_trace(
    name: str,
    max_attempts: int,
) -> tuple[StructuredReviewTrace, AttemptErrorClassifier | None]:
    """Start a fresh trace for one structured_review invocation and publish it to any active capture slot."""
    trace, classifier, _ = begin_structured_review_context(name, max_attempts)
    return trace, classifier


def clear_active_trace_error_ref() -> None:
    """Drop any transient propagating-exception reference held by the active capture slot."""
    slot = _ACTIVE_CAPTURE.get()
    if slot is not None:
        slot.clear_error_ref()


def begin_structured_review_context(
    name: str,
    max_attempts: int,
) -> tuple[StructuredReviewTrace, AttemptErrorClassifier | None, RetryStopCheck | None]:
    """Start a fresh trace and return any active classifier and retry-expiry predicate."""
    trace = StructuredReviewTrace(name=name, max_attempts=max_attempts)
    slot = _ACTIVE_CAPTURE.get()
    if slot is not None:
        slot.clear_error_ref()
        slot.trace = trace
        return trace, slot.classifier, slot.should_stop_retry
    return trace, None, None
