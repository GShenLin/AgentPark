"""Per-invocation structured_review trace capture wrappers for whole-round reviews."""
from __future__ import annotations

from contextlib import contextmanager, nullcontext
import json
from typing import Any, TYPE_CHECKING

from pydantic import ValidationError

from src.runtime_cancellation import CancellationRequested
from ..structured_review_trace import capture_structured_review_trace, safe_exception_name
from ..vision_response import VisualResponseError
from .review_error_classify import (
    assessment_schema, classify_validation_error, identification_schema, labels_schema,
)
from .review_grounding_classify import classify_value_error
from .review_transport_classify import classify_non_schema_error, classify_tool_response_error

if TYPE_CHECKING:
    from .review_diagnostics import EpisodeReviewRecorder

_TRUSTED_TRACE_STAGES: dict[str, str] = {
    k: k for k in (
        'setup', 'request', 'tool_response', 'schema_validation',
        'grounding_validation', 'retry_prompt',
    )
}


def _capture_call_trace(
    recorder: EpisodeReviewRecorder | None, *, stage: str, expected_name: str, schema_fn,
    is_debrief: bool = False, max_frames: int | None = None, transport_retry: bool | None = None,
    client: Any = None,
):
    if recorder is None:
        return nullcontext()

    @contextmanager
    def _ctx():
        inv_id = recorder.begin_invocation(stage, expected_name, client=client)

        def classify(attempt: int, err_stage: str, exc: Exception) -> dict[str, Any]:
            try:
                if err_stage == 'schema_validation' and isinstance(exc, ValidationError):
                    entry = classify_validation_error(exc, schema_fn(), stage='schema_validation')
                elif err_stage == 'grounding_validation' and isinstance(exc, ValueError) and not isinstance(exc, json.JSONDecodeError):
                    matched = recorder.match_grounding_rejection(exc) if is_debrief else None
                    entry = matched if matched is not None else classify_value_error(exc, stage='grounding_validation')
                elif isinstance(exc, VisualResponseError):
                    entry = classify_tool_response_error(exc)
                else:
                    entry = classify_non_schema_error(exc, stage=err_stage)
            except Exception as diag_exc:
                diag_entry = recorder.record_diagnostic_error('attempt_classify', diag_exc)
                safe_stage = _TRUSTED_TRACE_STAGES.get(err_stage, 'request') if type(err_stage) is str else 'request'
                entry = {
                    'stage': safe_stage, 'kind': 'unexpected_error',
                    'error_type': safe_exception_name(exc), 'reason': 'classification_failed',
                    'diagnostic_errors': [diag_entry],
                }
            recorder.remember_attempt_classification(inv_id, err_stage, exc, entry)
            out = dict(entry)
            out['attempt'] = attempt
            return out

        with capture_structured_review_trace(classify) as slot:
            try:
                yield slot
            except CancellationRequested as cancel_exc:
                recorder.capture_cancellation_reason(cancel_exc, inv_id=inv_id)
                raise
            finally:
                recorder.record_trace(
                    slot.trace, stage=stage, expected_name=expected_name,
                    invocation_id=inv_id, max_frames=max_frames, transport_retry=transport_retry,
                )
                recorder.finish_invocation(inv_id, stage=stage, expected_name=expected_name, client=client)

    return _ctx()


def capture_debrief_trace(
    recorder: EpisodeReviewRecorder | None, *, max_frames: int, transport_retry: bool, client: Any = None,
):
    return _capture_call_trace(
        recorder, stage='debrief_review', expected_name='debrief_episode',
        schema_fn=assessment_schema, is_debrief=True, max_frames=max_frames,
        transport_retry=transport_retry, client=client,
    )


def capture_meter_trace(recorder: EpisodeReviewRecorder | None, *, client: Any = None):
    return _capture_call_trace(
        recorder, stage='meter_identification', expected_name='identify_meter',
        schema_fn=identification_schema, client=client,
    )


def capture_study_trace(recorder: EpisodeReviewRecorder | None, *, client: Any = None):
    return _capture_call_trace(
        recorder, stage='study_read', expected_name='read_control_labels',
        schema_fn=labels_schema, client=client,
    )
