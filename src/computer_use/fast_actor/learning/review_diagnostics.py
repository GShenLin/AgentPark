"""Per-round debrief review trace recording and invocation-bound state tracking.

Binds every structured_review invocation to a unique invocation ID so unobserved
retries or second passes never borrow earlier attempt counts, consumes prior
invocation close errors at inter-call handoff boundaries with source attribution,
and isolates diagnostic observer/export faults visibly without disrupting retries.
"""
from __future__ import annotations

from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any

from ..structured_review_trace import StructuredReviewTrace, safe_exception_name
from .review_finalize import (
    finalize_review_cancellation,
    finalize_review_failure,
    finalize_review_success,
)
from .review_grounding_classify import (
    EMPTY_GROUNDING_ISSUES,
    build_grounding_failure,
    classify_debrief_check_rejection,
    classify_proven_grounding_issues,
    extract_debrief_check_items,
    extract_safe_proven_items,
)
from .review_trace_capture import (
    capture_debrief_trace,
    capture_meter_trace,
    capture_study_trace,
)
from .review_transport_classify import read_pending_close_error

_MAX_DIAGNOSTIC_ERRORS = 16
_VALID_PHASES = frozenset({
    'client_init', 'study_read', 'study_save', 'guide_prepare', 'prepare',
    'review_prepare', 'debrief_review', 'grounding_validation', 'memory_admission',
    'meter_identification', 'post_review_learning', 'publish_admission',
    'publish_cancel_check', 'save_strategy', 'client_close', 'post_commit',
})
_VALID_SUBSTAGES = frozenset({
    'fingerprint', 'detector_advance', 'motor_advance',
    'counter_proposals', 'opener_audit', 'lesson_commit', 'debrief_extract',
})
_TRUSTED_TRACE_STAGES: dict[str, str] = {
    k: k for k in (
        'setup', 'request', 'tool_response', 'schema_validation',
        'grounding_validation', 'retry_prompt',
    )
}
_TRUSTED_CLOSE_REASONS: dict[str, str] = {
    k: k for k in ('client_close_failed', 'close_error_read_failed')
}


def _clone_failure_entry(entry: dict[str, Any]) -> dict[str, Any]:
    out = {k: v for k, v in entry.items() if k != 'attempt'}
    for key in ('issues', 'metadata_errors', 'diagnostic_errors'):
        if isinstance(out.get(key), list):
            out[key] = [dict(item) if isinstance(item, dict) else item for item in out[key]]
    return out


@dataclass
class EpisodeReviewRecorder:
    """Thread-local per-round execution recorder for Campaign.complete()."""

    phase: str = 'client_init'
    substage: str | None = None
    debrief_pass_index: int = 0
    debrief_pass_reason: str | None = None
    invocation_seq: int = 0
    active_invocation_id: int | None = None
    latest_debrief_invocation_id: int | None = None
    calls: list[dict[str, Any]] = field(default_factory=list)
    _call_by_invocation: dict[int, dict[str, Any]] = field(default_factory=dict)
    _last_classified: tuple[int, str, Exception, dict[str, Any]] | None = None
    _bound_client: Any = None
    _interruption_source: Any = None
    _captured_cancellation: tuple[int | None, BaseException, str] | None = None
    _pending_handoff_invocation: tuple[int, str, str, Any] | None = None
    _first_prior_close_failure: tuple[Exception, str, str, str] | None = None
    _terminal_close_context: tuple[Exception, dict[str, str]] | None = None
    grounding_exc: ValueError | None = None
    grounding_failure: dict[str, Any] | None = None
    close_error: dict[str, Any] | None = None
    call_close_errors: list[dict[str, str]] = field(default_factory=list)
    diagnostic_errors: list[dict[str, str]] = field(default_factory=list)
    generated: bool = False
    committed: bool = False

    def bind_client(self, client: Any) -> None:
        self._bound_client = client

    def bind_interruption_source(self, source: Any) -> None:
        self._interruption_source = source

    def capture_cancellation_reason(self, exc: BaseException, *, inv_id: int | None = None) -> str:
        """Capture and memoize the observable interruption reason once per (invocation, exc)."""
        target_inv = inv_id if inv_id is not None else self.active_invocation_id
        captured = self._captured_cancellation
        if captured is not None and captured[0] == target_inv and captured[1] is exc:
            return captured[2]
        source = self._interruption_source
        if source is None:
            reason = 'review_interrupted'
        else:
            try:
                raw = source()
            except Exception as diag_exc:
                self.record_diagnostic_error('cancel_reason_capture', diag_exc)
                reason = 'review_interrupted'
            else:
                reason = raw if (type(raw) is str and raw) else 'review_interrupted'
        self._captured_cancellation = (target_inv, exc, reason)
        return reason

    def match_cancellation_reason(self, exc: BaseException) -> str | None:
        captured = self._captured_cancellation
        if captured is None:
            return None
        captured_inv_id, captured_exc, reason = captured
        if captured_inv_id != self.active_invocation_id or captured_exc is not exc:
            return None
        return reason

    def _consume_prior_invocation_close_error(self, next_client: Any) -> None:
        handoff_info = self._pending_handoff_invocation
        self._pending_handoff_invocation = None
        if handoff_info is None or next_client is None:
            return
        prev_inv_id, prev_call, prev_stage, prev_client = handoff_info
        if prev_client is not next_client:
            return
        pending_close, read_exc = read_pending_close_error(prev_client)
        if pending_close is not None:
            self.record_call_close_error(
                prev_inv_id, source_call=prev_call, source_stage=prev_stage,
                exc=pending_close, reason='client_close_failed',
            )
        elif read_exc is not None:
            self.record_call_close_error(
                prev_inv_id, source_call=prev_call, source_stage=prev_stage,
                exc=read_exc, reason='close_error_read_failed',
            )

    def record_call_close_error(
        self, inv_id: int, *, source_call: str, source_stage: str,
        exc: Exception, reason: str = 'client_close_failed',
    ) -> None:
        safe_reason = _TRUSTED_CLOSE_REASONS.get(reason, 'client_close_failed') if type(reason) is str else 'client_close_failed'
        entry = {
            'stage': 'client_close', 'kind': 'close_error',
            'error_type': safe_exception_name(exc), 'reason': safe_reason,
            'source_call': source_call, 'source_stage': source_stage,
        }
        call_entry = self._call_by_invocation.get(inv_id)
        if call_entry is not None:
            call_entry['client_close_error'] = dict(entry)
        if len(self.call_close_errors) < _MAX_DIAGNOSTIC_ERRORS:
            self.call_close_errors.append(dict(entry))
        if self._first_prior_close_failure is None:
            self._first_prior_close_failure = (exc, safe_reason, source_call, source_stage)

    def take_prior_close_failure(self) -> tuple[Exception, str, str, str] | None:
        item = self._first_prior_close_failure
        self._first_prior_close_failure = None
        return item

    def set_terminal_close_context(
        self,
        exc: Exception,
        *,
        reason: str,
        source_call: str | None = None,
        source_stage: str | None = None,
    ) -> None:
        safe_reason = _TRUSTED_CLOSE_REASONS.get(reason, 'client_close_failed') if type(reason) is str else 'client_close_failed'
        ctx: dict[str, str] = {'reason': safe_reason}
        if type(source_call) is str and source_call:
            ctx['source_call'] = source_call
        if type(source_stage) is str and source_stage:
            ctx['source_stage'] = source_stage
        self._terminal_close_context = (exc, ctx)

    def match_terminal_close_context(self, exc: BaseException) -> dict[str, str] | None:
        if self._terminal_close_context is not None and self._terminal_close_context[0] is exc:
            return dict(self._terminal_close_context[1])
        return None

    def mark_phase(self, phase: str, *, substage: str | None = None) -> None:
        self.phase = phase if phase in _VALID_PHASES else 'prepare'
        self.substage = substage if substage in _VALID_SUBSTAGES else None

    def begin_debrief_pass(self, reason: str) -> None:
        self.debrief_pass_index += 1
        self.debrief_pass_reason = reason if reason in ('initial', 'after_meter_calibration') else 'initial'
        self.mark_phase('debrief_review')

    def begin_invocation(self, stage: str, expected_name: str, *, client: Any = None) -> int:
        active_client = client if client is not None else self._bound_client
        self._consume_prior_invocation_close_error(active_client)
        self.invocation_seq += 1
        inv_id = self.invocation_seq
        self.active_invocation_id = inv_id
        self._last_classified = None
        self._captured_cancellation = None
        if expected_name == 'debrief_episode':
            self.latest_debrief_invocation_id = inv_id
        self.mark_phase(stage)
        return inv_id

    def finish_invocation(self, inv_id: int, *, stage: str, expected_name: str, client: Any = None) -> None:
        active_client = client if client is not None else self._bound_client
        if active_client is not None:
            self._pending_handoff_invocation = (inv_id, expected_name, stage, active_client)

    def call_for_invocation(self, inv_id: int | None) -> dict[str, Any] | None:
        return self._call_by_invocation.get(inv_id) if inv_id is not None else None

    def record_diagnostic_error(self, stage: str, exc: BaseException) -> dict[str, str]:
        entry = {'stage': stage, 'error_type': safe_exception_name(exc)}
        if len(self.diagnostic_errors) < _MAX_DIAGNOSTIC_ERRORS:
            self.diagnostic_errors.append(entry)
        return dict(entry)

    def remember_attempt_classification(
        self, inv_id: int, err_stage: str, exc: Exception, entry: dict[str, Any],
    ) -> None:
        self._last_classified = (inv_id, err_stage, exc, _clone_failure_entry(entry))

    def match_attempt_classification(
        self, inv_id: int | None, exc: BaseException, *, expected_stage: str | None = None,
    ) -> dict[str, Any] | None:
        cached = self._last_classified
        if cached is None or inv_id is None:
            return None
        cached_inv_id, cached_stage, cached_exc, snapshot = cached
        if cached_inv_id != inv_id or cached_exc is not exc:
            return None
        if expected_stage is not None and cached_stage != expected_stage:
            return None
        return _clone_failure_entry(snapshot)

    def record_proven_grounding_rejection(self, exc: ValueError, items: Sequence[tuple[str, str]]) -> None:
        try:
            extracted = extract_safe_proven_items(items)
        except Exception as diag_exc:
            diag_entry = self.record_diagnostic_error('grounding_observer', diag_exc)
            self.grounding_exc = exc
            self.grounding_failure = build_grounding_failure(EMPTY_GROUNDING_ISSUES, diag_entry=diag_entry)
            return
        try:
            classified = classify_proven_grounding_issues(extracted)
        except Exception as diag_exc:
            diag_entry = self.record_diagnostic_error('grounding_observer', diag_exc)
            classified = build_grounding_failure(extracted, diag_entry=diag_entry)
        self.grounding_exc = exc
        self.grounding_failure = classified

    def record_debrief_check_rejection(self, exc: ValueError, reviewed: Any, frames: set[int], questions: set[int]) -> None:
        try:
            extracted = extract_debrief_check_items(reviewed, frames, questions)
        except Exception as diag_exc:
            diag_entry = self.record_diagnostic_error('grounding_observer', diag_exc)
            self.grounding_exc = exc
            self.grounding_failure = build_grounding_failure(EMPTY_GROUNDING_ISSUES, diag_entry=diag_entry)
            return
        try:
            classified = classify_debrief_check_rejection(extracted)
        except Exception as diag_exc:
            diag_entry = self.record_diagnostic_error('grounding_observer', diag_exc)
            classified = build_grounding_failure(extracted, diag_entry=diag_entry)
        self.grounding_exc = exc
        self.grounding_failure = classified

    def match_grounding_rejection(self, exc: BaseException) -> dict[str, Any] | None:
        if self.grounding_exc is exc and self.grounding_failure is not None:
            return _clone_failure_entry(self.grounding_failure)
        return None

    def record_close_error(self, exc: Exception, *, reason: str = 'client_close_failed') -> None:
        safe_reason = _TRUSTED_CLOSE_REASONS.get(reason, 'client_close_failed') if type(reason) is str else 'client_close_failed'
        self.close_error = {
            'stage': 'client_close', 'kind': 'close_error',
            'error_type': safe_exception_name(exc), 'reason': safe_reason,
        }

    def record_trace(
        self, trace: StructuredReviewTrace | None, *, stage: str, expected_name: str,
        invocation_id: int, max_frames: int | None = None, transport_retry: bool | None = None,
    ) -> None:
        if trace is None:
            return
        try:
            trace_name = trace.name
        except Exception as diag_exc:
            self.record_diagnostic_error('trace_export', diag_exc)
            return
        if trace_name != expected_name:
            return
        entry: dict[str, Any] = {'call': expected_name, 'stage': stage}
        if expected_name == 'debrief_episode':
            if self.debrief_pass_index > 0:
                entry['pass_index'] = self.debrief_pass_index
            if self.debrief_pass_reason:
                entry['pass_reason'] = self.debrief_pass_reason
            if max_frames is not None:
                entry['max_frames'] = max_frames
            if transport_retry is not None:
                entry['transport_retry'] = transport_retry
        try:
            receipt = trace.to_receipt()
            if isinstance(receipt, dict):
                entry.update(receipt)
            else:
                diag_entry = self.record_diagnostic_error('trace_export', TypeError('invalid_trace_receipt'))
                entry['trace_export_failed'] = True
                entry['diagnostic_errors'] = [diag_entry]
        except Exception as diag_exc:
            diag_entry = self.record_diagnostic_error('trace_export', diag_exc)
            entry['trace_export_failed'] = True
            entry['diagnostic_errors'] = [diag_entry]
        try:
            last_stage = getattr(trace, 'last_stage', None)
        except Exception as diag_exc:
            self.record_diagnostic_error('trace_export', diag_exc)
            last_stage = None
        canonical_stage = _TRUSTED_TRACE_STAGES.get(last_stage) if type(last_stage) is str else None
        if canonical_stage is not None:
            entry['last_stage'] = canonical_stage
        self.calls.append(entry)
        self._call_by_invocation[invocation_id] = entry


_ACTIVE_RECORDER: ContextVar[EpisodeReviewRecorder | None] = ContextVar(
    'computer_use_episode_review_recorder',
    default=None,
)


def current_review_recorder() -> EpisodeReviewRecorder | None:
    return _ACTIVE_RECORDER.get()


@contextmanager
def active_review_recorder(recorder: EpisodeReviewRecorder) -> Iterator[EpisodeReviewRecorder]:
    token = _ACTIVE_RECORDER.set(recorder)
    try:
        yield recorder
    finally:
        _ACTIVE_RECORDER.reset(token)


__all__ = [
    'EpisodeReviewRecorder',
    'active_review_recorder',
    'capture_debrief_trace',
    'capture_meter_trace',
    'capture_study_trace',
    'classify_debrief_check_rejection',
    'classify_proven_grounding_issues',
    'current_review_recorder',
    'finalize_review_cancellation',
    'finalize_review_failure',
    'finalize_review_success',
]
