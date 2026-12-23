"""Receipt finalization and terminal failure classification for whole-round debrief reviews.

Separates final receipt state transitions and bounded summary generation from
in-flight trace recording in ``review_diagnostics.py``.
"""
from __future__ import annotations

import json
from typing import Any, TYPE_CHECKING

from pydantic import ValidationError

from ..structured_review_trace import safe_exception_name
from ..vision_response import VisualResponseError
from .review_error_classify import (
    assessment_schema, classify_validation_error, debrief_schema, identification_schema, labels_schema,
)
from .review_grounding_classify import (
    MAX_ERROR_SUMMARY_CHARS, classify_value_error, format_safe_error_summary,
)
from .review_transport_classify import classify_non_schema_error, classify_tool_response_error

if TYPE_CHECKING:
    from .review_diagnostics import EpisodeReviewRecorder

_LIFECYCLE_STAGES = frozenset({'save_strategy', 'study_save', 'client_close', 'post_review_learning'})
_STAGE_TO_CALL = {
    'debrief_review': 'debrief_episode',
    'grounding_validation': 'debrief_episode',
    'meter_identification': 'identify_meter',
    'study_read': 'read_control_labels',
}


def _debrief_calls(recorder: EpisodeReviewRecorder) -> list[dict[str, Any]]:
    return [c for c in recorder.calls if c.get('call') == 'debrief_episode']


def _debrief_calls_for_pass(debriefs: list[dict[str, Any]], pass_index: int) -> list[dict[str, Any]]:
    return list(debriefs) if pass_index <= 0 else [c for c in debriefs if c.get('pass_index') == pass_index]


def _active_call_for_stage(recorder: EpisodeReviewRecorder, stage: str) -> dict[str, Any] | None:
    expected = _STAGE_TO_CALL.get(stage)
    if expected is None:
        return None
    call = recorder.call_for_invocation(recorder.active_invocation_id)
    return call if (call is not None and call.get('call') == expected) else None


def _attach_call_summary_to_state(
    state: dict[str, Any], call: dict[str, Any] | None, *,
    debrief_calls: list[dict[str, Any]], pass_calls: list[dict[str, Any]], pass_index: int,
) -> None:
    if pass_index > 1:
        state['debrief_pass'] = pass_index
    if len(debrief_calls) > 1:
        state['total_debrief_calls'] = len(debrief_calls)
    if call is None:
        return
    if type(call.get('attempts')) is int:
        state['attempts'] = call['attempts']
    if type(call.get('retries')) is int:
        state['retries'] = call['retries']
    if call.get('call') == 'debrief_episode' and any(c.get('transport_retry') for c in pass_calls):
        state['transport_retry'] = True


def _classify_terminal_failure(
    recorder: EpisodeReviewRecorder,
    exc: Exception,
    *,
    failed_call: dict[str, Any] | None = None,
    active_call: dict[str, Any] | None = None,
) -> dict[str, Any]:
    phase = recorder.phase
    if phase in _LIFECYCLE_STAGES:
        out = classify_non_schema_error(exc, stage=phase, substage=recorder.substage)
        if phase == 'client_close':
            ctx = recorder.match_terminal_close_context(exc)
            if ctx is not None:
                out['reason'] = ctx['reason']
                if 'source_call' in ctx:
                    out['source_call'] = ctx['source_call']
                if 'source_stage' in ctx:
                    out['source_stage'] = ctx['source_stage']
        return out
    observed_call = failed_call if failed_call is not None else active_call
    trace_stage = observed_call.get('last_stage') if observed_call is not None else None
    if trace_stage in ('setup', 'retry_prompt'):
        return classify_non_schema_error(exc, stage=trace_stage)
    if failed_call is not None or (active_call is not None and active_call.get('trace_export_failed')):
        cached = recorder.match_attempt_classification(
            recorder.active_invocation_id, exc, expected_stage=trace_stage,
        )
        if cached is not None:
            return cached
    if trace_stage == 'request':
        return classify_non_schema_error(exc, stage='request')
    if isinstance(exc, json.JSONDecodeError):
        return classify_non_schema_error(exc, stage=phase)
    matched = recorder.match_grounding_rejection(exc)
    if matched is not None:
        return matched
    if isinstance(exc, ValidationError):
        if phase == 'meter_identification':
            return classify_validation_error(exc, identification_schema(), stage='schema_validation')
        if phase == 'study_read':
            return classify_validation_error(exc, labels_schema(), stage='schema_validation')
        if phase in ('memory_admission', 'publish_admission'):
            return classify_validation_error(exc, debrief_schema(), stage=phase)
        return classify_validation_error(exc, assessment_schema(), stage='schema_validation')
    if isinstance(exc, VisualResponseError):
        return classify_tool_response_error(exc)
    if isinstance(exc, ValueError):
        if trace_stage == 'grounding_validation' or phase == 'grounding_validation':
            return classify_value_error(exc, stage='grounding_validation')
        if phase in ('memory_admission', 'publish_admission', 'study_read', 'meter_identification', 'review_prepare'):
            return classify_value_error(exc, stage=phase)
    return classify_non_schema_error(exc, stage=phase, substage=recorder.substage)


def _finalize_diag(
    recorder: EpisodeReviewRecorder, *, outcome: str, committed: bool,
    stage: str | None = None, interruption: str | None = None, final_failure: dict[str, Any] | None = None,
) -> dict[str, Any]:
    diag: dict[str, Any] = {'outcome': outcome, 'committed': committed}
    if stage is not None:
        diag['stage'] = stage
    if interruption is not None:
        diag['interruption'] = interruption
    if final_failure is not None:
        diag['final_failure'] = final_failure
    if recorder.generated and not committed:
        diag['generated'] = True
    if recorder.calls:
        diag['calls'] = [dict(c) for c in recorder.calls]
    if recorder.close_error is not None:
        diag['client_close_error'] = dict(recorder.close_error)
    if recorder.call_close_errors:
        diag['call_close_errors'] = [dict(e) for e in recorder.call_close_errors]
    if recorder.diagnostic_errors:
        diag['diagnostic_errors'] = [dict(e) for e in recorder.diagnostic_errors]
    return diag


def finalize_review_success(
    recorder: EpisodeReviewRecorder, row: dict[str, Any], state: dict[str, Any], report: dict[str, Any],
) -> None:
    """Attach local trace diagnostics and concise invocation-bound summary fields after _publish_review."""
    committed = report.get('status') == 'reviewed' and 'review' in row
    debriefs = _debrief_calls(recorder)
    final_pass = recorder.debrief_pass_index
    final_pass_calls = _debrief_calls_for_pass(debriefs, final_pass)
    latest_final = recorder.call_for_invocation(recorder.latest_debrief_invocation_id)
    if latest_final is not None and final_pass > 0 and latest_final.get('pass_index') != final_pass:
        latest_final = None
    pass_transport_retry = latest_final is not None and any(c.get('transport_retry') for c in final_pass_calls)
    repaired = bool(
        committed and latest_final is not None
        and (latest_final.get('outcome') == 'repaired' or pass_transport_retry)
    )
    state['committed'] = committed
    if committed:
        _attach_call_summary_to_state(
            state, latest_final, debrief_calls=debriefs, pass_calls=final_pass_calls, pass_index=final_pass,
        )
        if repaired:
            state['repaired'] = True
    outcome = str(report.get('status') or 'completed') if not committed else ('repaired' if repaired else 'succeeded')
    row['review_diagnostics'] = _finalize_diag(recorder, outcome=outcome, committed=committed)


def finalize_review_cancellation(
    recorder: EpisodeReviewRecorder, row: dict[str, Any], state: dict[str, Any], stop: str,
) -> None:
    """Clear uncommitted payload FIRST, then update review_state and attach local diagnostics."""
    committed = 'review' in row and state.get('status') == 'committed'
    cancel_status = 'expired' if stop == 'review_expired' else 'cancelled'
    if not committed:
        row.pop('uncommitted_review', None)
        state['status'] = cancel_status
    state.update(committed=committed, interruption=stop, stage=recorder.phase)
    if recorder.generated and not committed:
        state['generated'] = True
    debriefs = _debrief_calls(recorder)
    active_call = _active_call_for_stage(recorder, recorder.phase)
    cancelled_call = active_call if (active_call is not None and active_call.get('outcome') == 'cancelled') else None
    pass_index = recorder.debrief_pass_index if cancelled_call is not None and cancelled_call.get('call') == 'debrief_episode' else 0
    _attach_call_summary_to_state(
        state, cancelled_call, debrief_calls=debriefs if cancelled_call is not None else [],
        pass_calls=_debrief_calls_for_pass(debriefs, pass_index), pass_index=pass_index,
    )
    row['review_diagnostics'] = _finalize_diag(
        recorder, outcome=cancel_status, committed=committed, stage=recorder.phase, interruption=stop,
    )


def finalize_review_failure(
    recorder: EpisodeReviewRecorder, row: dict[str, Any], state: dict[str, Any], exc: Exception,
) -> None:
    """Clear uncommitted payload FIRST, then classify terminal failure and finalize receipts safely."""
    committed = 'review' in row and state.get('status') == 'committed'
    stage = recorder.phase
    if committed:
        state['committed'] = True
        if stage == 'client_close':
            state['close_failed'] = True
            outcome = 'close_failed'
        else:
            outcome = 'post_commit_failed'
    else:
        row.pop('uncommitted_review', None)
        state['status'] = 'failed'
        state['committed'] = False
        outcome = 'failed'
    if recorder.generated and not committed:
        state['generated'] = True

    debriefs = _debrief_calls(recorder)
    active_call = _active_call_for_stage(recorder, stage)
    failed_call = active_call if (active_call is not None and active_call.get('outcome') == 'failed') else None
    try:
        final_failure = _classify_terminal_failure(
            recorder, exc, failed_call=failed_call, active_call=active_call,
        )
    except Exception as diag_exc:
        diag_entry = recorder.record_diagnostic_error('terminal_classify', diag_exc)
        final_failure = {
            'stage': stage, 'kind': 'unexpected_error',
            'error_type': safe_exception_name(exc), 'reason': 'classification_failed',
            'diagnostic_errors': [diag_entry],
        }

    state.update(stage=stage, error_type=final_failure['error_type'], reason=final_failure['reason'])
    pass_index = recorder.debrief_pass_index if (failed_call is not None and failed_call.get('call') == 'debrief_episode') else 0
    _attach_call_summary_to_state(
        state, failed_call, debrief_calls=debriefs if failed_call is not None else [],
        pass_calls=_debrief_calls_for_pass(debriefs, pass_index), pass_index=pass_index,
    )
    try:
        summary = format_safe_error_summary(
            stage=stage, final_failure=final_failure, active_call=failed_call, committed=committed,
        )
    except Exception as diag_exc:
        recorder.record_diagnostic_error('error_summary', diag_exc)
        summary = f"{stage} failed ({final_failure['error_type']}: {final_failure['reason']})"[:MAX_ERROR_SUMMARY_CHARS]
    row['review_diagnostics'] = _finalize_diag(
        recorder, outcome=outcome, committed=committed, stage=stage, final_failure=final_failure,
    )
    row['error'] = summary
