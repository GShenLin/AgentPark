"""Sanitized contract, context, plan, and lifecycle diagnostics for TacticalActor."""
from __future__ import annotations

from typing import Any

from pydantic import ValidationError

from ...realtime.directions import STANDARD as STANDARD_DIRECTIONS
from ..structured_review_trace import StructuredReviewTrace, safe_exception_name
from ..vision_response import VisualResponseError
from .tactics_transport_diagnostics import (
    classify_request_error,
    classify_stage_error,
    classify_tool_response_error,
    consume_client_close_error,
    error_label_from_failure,
    sanitize_error_label,
)

MAX_DIAGNOSTIC_ISSUES = 6
_KNOWN_PYDANTIC_ERROR_TYPES: dict[str, str] = {k: k for k in (
    'assertion_error', 'bool_parsing', 'bool_type', 'bytes_invalid_encoding',
    'bytes_too_long', 'bytes_too_short', 'bytes_type', 'date_parsing', 'date_type',
    'datetime_parsing', 'datetime_type', 'decimal_max_digits', 'decimal_max_places',
    'decimal_parsing', 'decimal_type', 'decimal_whole_digits', 'dict_type', 'enum',
    'extra_forbidden', 'finite_number', 'float_parsing', 'float_type', 'frozen_field',
    'frozen_instance', 'frozen_set_type', 'greater_than', 'greater_than_equal',
    'int_from_float', 'int_parsing', 'int_parsing_size', 'int_type', 'invalid_key',
    'is_instance_of', 'is_subclass_of', 'iterable_type', 'json_invalid', 'json_type',
    'less_than', 'less_than_equal', 'list_type', 'literal_error', 'mapping_type',
    'missing', 'model_attributes_type', 'model_type', 'multiple_of', 'none_required',
    'recursion_loop', 'set_type', 'string_not_ascii', 'string_pattern_mismatch',
    'string_sub_type', 'string_too_long', 'string_too_short', 'string_type',
    'string_unicode', 'time_parsing', 'time_type', 'too_long', 'too_short',
    'tuple_type', 'union_tag_invalid', 'union_tag_not_found', 'url_parsing',
    'url_type', 'uuid_parsing', 'uuid_type', 'value_error',
)}

# Strict allowlist of schema fields for choose_timing_trial (Choice / TimingWindow / Interaction / Rectangle).
_RECTANGLE_SCHEMA: dict[str, Any] = {'left': None, 'top': None, 'right': None, 'bottom': None}
_TIMING_WINDOW_SCHEMA: dict[str, Any] = {
    'binding': None, 'companion': None, 'earliest_ms': None, 'latest_ms': None,
    'hold_ms': None, 'interrupt': None, 'fallback_binding': None,
    'fallback_companion': None, 'fallback_hold_ms': None,
}
_INTERACTION_SCHEMA: dict[str, Any] = {'bindings': 'list', 'region': _RECTANGLE_SCHEMA, 'hold_ms': None}
_CHOICE_SCHEMA: dict[str, Any] = {
    'recall': 'list', 'interaction': _INTERACTION_SCHEMA, 'experiment': _TIMING_WINDOW_SCHEMA,
    'used_note': None, 'reason': None,
}
_GUARD_FALLBACK_SCHEMA: dict[str, Any] = {'control': None, 'companion': None, 'hold_ms': None}
_GUARD_PLAN_SCHEMA: dict[str, Any] = {
    'control': None, 'companion': None, 'hold_ms': None, 'earliest_ms': None,
    'latest_ms': None, 'learned_state': None, 'interrupt': None, 'fallback': _GUARD_FALLBACK_SCHEMA,
}
_GUARD_TO_EXPERIMENT_FIELD: dict[str, str] = {
    'control': 'experiment.binding', 'companion': 'experiment.companion', 'hold_ms': 'experiment.hold_ms',
    'earliest_ms': 'experiment.earliest_ms', 'latest_ms': 'experiment.latest_ms', 'interrupt': 'experiment.interrupt',
    'fallback': 'experiment.fallback_binding', 'fallback.control': 'experiment.fallback_binding',
    'fallback.companion': 'experiment.fallback_companion', 'fallback.hold_ms': 'experiment.fallback_hold_ms',
}
_FALLBACK_TO_EXPERIMENT_FIELD: dict[str, str] = {
    'control': 'experiment.fallback_binding', 'companion': 'experiment.fallback_companion', 'hold_ms': 'experiment.fallback_hold_ms',
}


def sanitize_error_type(raw_type: Any) -> str:
    """Keep only canonical built-in str Pydantic validation error type identifiers."""
    if type(raw_type) is str:
        canonical = _KNOWN_PYDANTIC_ERROR_TYPES.get(raw_type)
        if canonical is not None:
            return canonical
    return 'validation_error'


def sanitize_schema_loc(loc: tuple[Any, ...], schema_tree: dict[str, Any] = _CHOICE_SCHEMA) -> str:
    """Walk `loc` strictly through allowlisted schema keys; never emit untrusted keys or arbitrary indices."""
    parts: list[str] = []
    node: Any = schema_tree
    for segment in loc:
        if type(segment) is int:
            if node == 'list' and parts:
                parts[-1] = f'{parts[-1]}[]'
                node = None
            break
        if type(segment) is str and isinstance(node, dict) and segment in node:
            for key in node:
                if key == segment:
                    parts.append(key)
                    node = node[key]
                    break
            continue
        break
    return '.'.join(parts) if parts else 'root'


def _reason_for_choice_issue(field: str, error_type: str, msg: str) -> str:
    if error_type == 'json_invalid':
        return 'invalid_json'
    if error_type == 'extra_forbidden':
        return 'extra_field_forbidden'
    if error_type == 'missing':
        return 'missing_required_field'
    if field == 'reason' and error_type == 'string_too_long':
        return 'reason_too_long'
    if field == 'reason' and error_type == 'string_too_short':
        return 'reason_empty'
    if field == 'interaction.bindings' and error_type == 'too_short':
        return 'empty_interaction_bindings'
    if error_type == 'value_error':
        if 'nonempty interval of lead times' in msg:
            return 'empty_timing_interval'
        if 'requires fallback_binding' in msg:
            return 'fallback_requires_binding'
        if 'must have positive area' in msg:
            return 'invalid_interaction_region'
    return 'schema_constraint_violation'


def _attach_issue_counts(payload: dict[str, Any], total_issues: int, kept_issues: int) -> dict[str, Any]:
    if total_issues > kept_issues:
        payload['issue_total'] = total_issues
        payload['omitted_issues'] = total_issues - kept_issues
    return payload


def classify_choice_validation_error(exc: ValidationError) -> dict[str, Any]:
    """Extract sanitized stage, stable business reason, allowlisted issues, and omission counts."""
    all_errors = exc.errors()
    issues: list[dict[str, str]] = []
    for err in all_errors[:MAX_DIAGNOSTIC_ISSUES]:
        raw_loc = err.get('loc')
        loc_tuple = tuple(raw_loc) if isinstance(raw_loc, (tuple, list)) else ()
        field = sanitize_schema_loc(loc_tuple, _CHOICE_SCHEMA)
        error_type = sanitize_error_type(err.get('type'))
        msg = err.get('msg') if isinstance(err.get('msg'), str) else ''
        reason = _reason_for_choice_issue(field, error_type, msg)
        issues.append({'field': field, 'error_type': error_type, 'reason': reason})
    payload: dict[str, Any] = {
        'stage': 'choice_validation',
        'error_type': 'ValidationError',
        'reason': issues[0]['reason'] if issues else 'schema_constraint_violation',
        'issues': issues,
    }
    return _attach_issue_counts(payload, len(all_errors), len(issues))


def classify_structured_attempt_error(attempt: int, phase: str, exc: Exception) -> dict[str, Any]:
    """Attempt-error callback for capture_structured_review_trace inside TacticalActor._choose."""
    if phase == 'schema_validation' and isinstance(exc, ValidationError):
        entry = classify_choice_validation_error(exc)
    elif isinstance(exc, VisualResponseError):
        entry = classify_tool_response_error(exc)
    elif phase == 'setup':
        entry = classify_stage_error('setup', 'schema_setup_error', exc)
    elif phase == 'retry_prompt':
        entry = classify_stage_error('retry_prompt', 'retry_prompt_build_error', exc)
    else:
        entry = classify_request_error(exc)
    entry['attempt'] = attempt
    return entry


def classify_context_error(reason: str, field: str, exc: Exception) -> dict[str, Any]:
    """Build sanitized failure payload for post-review context validation errors."""
    return {
        'stage': 'context_validation',
        'error_type': safe_exception_name(exc),
        'reason': reason,
        'issues': [{'field': field, 'error_type': 'business_rule', 'reason': reason}],
    }


def _chord_conflict_reason(primary_control: str | None, companion_control: str | None, *, is_fallback: bool) -> str:
    if primary_control is not None and companion_control is not None:
        if primary_control == companion_control:
            return 'duplicate_fallback_control' if is_fallback else 'duplicate_primary_control'
        if any({a, b} == {primary_control, companion_control} for a, b in STANDARD_DIRECTIONS.opposing):
            return 'opposing_fallback_directions' if is_fallback else 'opposing_primary_directions'
    return 'invalid_guard_fallback' if is_fallback else 'invalid_guard_plan'


def classify_plan_error(experiment: Any, bindings: dict[int, Any], exc: Exception) -> dict[str, Any]:
    """Build sanitized failure payload for TimingWindow.plan() binding and GuardPlan/GuardFallback errors."""
    if isinstance(exc, ValidationError):
        is_fallback = exc.title == 'GuardFallback'
        schema_tree = _GUARD_FALLBACK_SCHEMA if is_fallback else _GUARD_PLAN_SCHEMA
        field_map = _FALLBACK_TO_EXPERIMENT_FIELD if is_fallback else _GUARD_TO_EXPERIMENT_FIELD
        all_errors = exc.errors()
        issues: list[dict[str, str]] = []
        for err in all_errors[:MAX_DIAGNOSTIC_ISSUES]:
            raw_loc = err.get('loc')
            loc_tuple = tuple(raw_loc) if isinstance(raw_loc, (tuple, list)) else ()
            raw_field = sanitize_schema_loc(loc_tuple, schema_tree)
            error_type = sanitize_error_type(err.get('type'))
            msg = err.get('msg') if isinstance(err.get('msg'), str) else ''
            if error_type == 'value_error' and 'distinct compatible controls for a chord' in msg:
                if is_fallback:
                    b_row = bindings.get(getattr(experiment, 'fallback_binding', None))
                    c_row = bindings.get(getattr(experiment, 'fallback_companion', None))
                    field = 'experiment.fallback_companion'
                else:
                    b_row = bindings.get(getattr(experiment, 'binding', None))
                    c_row = bindings.get(getattr(experiment, 'companion', None))
                    field = 'experiment.companion'
                reason = _chord_conflict_reason(
                    b_row[1] if b_row else None, c_row[1] if c_row else None, is_fallback=is_fallback,
                )
            else:
                field = field_map.get(raw_field, 'experiment.fallback_binding' if is_fallback else 'experiment')
                reason = 'invalid_guard_fallback' if is_fallback else 'invalid_guard_plan'
            issues.append({'field': field, 'error_type': error_type, 'reason': reason})
        payload: dict[str, Any] = {
            'stage': 'plan_build',
            'error_type': 'ValidationError',
            'reason': issues[0]['reason'] if issues else ('invalid_guard_fallback' if is_fallback else 'invalid_guard_plan'),
            'issues': issues,
        }
        return _attach_issue_counts(payload, len(all_errors), len(issues))

    msg = str(exc)
    if 'No observed binding' in msg:
        field, reason = 'experiment.binding', 'unknown_binding'
    elif 'Unknown companion binding' in msg:
        field, reason = 'experiment.companion', 'unknown_companion_binding'
    elif 'Unknown fallback companion binding' in msg:
        field, reason = 'experiment.fallback_companion', 'unknown_fallback_companion_binding'
    elif 'Unknown fallback binding' in msg:
        field, reason = 'experiment.fallback_binding', 'unknown_fallback_binding'
    else:
        field, reason = 'experiment', 'plan_build_error'
    return {
        'stage': 'plan_build',
        'error_type': safe_exception_name(exc),
        'reason': reason,
        'issues': [{'field': field, 'error_type': 'business_rule', 'reason': reason}],
    }


def classify_interaction_error(exc: Exception) -> dict[str, Any]:
    """Build sanitized failure payload for Interaction.watch() errors."""
    msg = str(exc)
    reason = ('empty_interaction_bindings' if 'at least one' in msg else
              'invalid_interaction_binding' if 'single-key press bindings' in msg else 'interaction_build_error')
    return {
        'stage': 'interaction_build', 'error_type': safe_exception_name(exc), 'reason': reason,
        'issues': [{'field': 'interaction.bindings', 'error_type': 'business_rule', 'reason': reason}],
    }


def cancellation_metadata(stage: str, *, stop: Any, epoch: Any) -> dict[str, str]:
    """Build sanitized cancellation metadata distinguishing stop, epoch change, and external cancel."""
    reason = ('actor_stopped' if getattr(stop, 'is_set', lambda: False)() else
              'epoch_changed' if getattr(epoch, 'is_set', lambda: False)() else 'cancelled')
    return {'stage': stage, 'reason': reason}


def cancel_stage_from_trace(trace: StructuredReviewTrace | None, fallback_stage: str) -> str:
    """Resolve safe cancellation stage from real structured_review trace when available."""
    if trace is None or fallback_stage != 'request':
        return fallback_stage
    if trace.last_stage == 'schema_validation':
        return 'choice_validation'
    return trace.last_stage if trace.last_stage in ('setup', 'request', 'tool_response', 'choice_validation', 'retry_prompt') else 'request'


def expiry_metadata(stage: str, reason: str) -> dict[str, str]:
    """Build sanitized expiry metadata for obsolete / expired_encounter / expired_observation proposals."""
    return {'stage': stage, 'reason': reason}


def tick_obsolete_reason(epoch_changed: bool, timed_out: bool, superseded_frame: bool) -> str | None:
    return 'epoch_changed' if epoch_changed else 'stale_timeout' if timed_out else 'superseded_frame' if superseded_frame else None


def apply_obsolete_reason(epoch_changed: bool, timed_out: bool, policy_mismatch: bool) -> str | None:
    return 'epoch_changed' if epoch_changed else 'stale_timeout' if timed_out else 'policy_mismatch' if policy_mismatch else None


def classify_choose_failure(
    *,
    stage: str,
    exc: Exception,
    result: Any,
    bindings: dict[int, Any],
    trace: StructuredReviewTrace | None = None,
    context_issue: tuple[str, str] | None = None,
    cached_failure: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Dispatch sanitized failure classification for every stage of TacticalActor._choose."""
    if stage == 'request':
        if trace is not None and trace.last_stage == 'setup':
            return classify_stage_error('setup', 'schema_setup_error', exc)
        if trace is not None and trace.last_stage == 'retry_prompt':
            return classify_stage_error('retry_prompt', 'retry_prompt_build_error', exc)
        if cached_failure is not None:
            return dict(cached_failure)
        if isinstance(exc, ValidationError) and (trace is None or trace.last_stage == 'schema_validation'):
            return classify_choice_validation_error(exc)
        if isinstance(exc, VisualResponseError):
            return classify_tool_response_error(exc)
        return classify_request_error(exc)
    if stage == 'client_close':
        return classify_stage_error('client_close', 'client_close_error', exc)
    if stage == 'context_validation':
        reason, field = context_issue or ('context_validation_error', 'root')
        return classify_context_error(reason, field, exc)
    if stage == 'plan_build':
        return classify_plan_error(getattr(result, 'experiment', None), bindings, exc)
    if stage == 'interaction_build':
        return classify_interaction_error(exc)
    return classify_stage_error('unexpected', 'unexpected_error', exc)


__all__ = [
    'MAX_DIAGNOSTIC_ISSUES',
    '_CHOICE_SCHEMA', '_GUARD_FALLBACK_SCHEMA', '_GUARD_PLAN_SCHEMA',
    '_INTERACTION_SCHEMA', '_RECTANGLE_SCHEMA', '_TIMING_WINDOW_SCHEMA',
    'apply_obsolete_reason', 'cancel_stage_from_trace', 'cancellation_metadata',
    'classify_choice_validation_error', 'classify_choose_failure', 'classify_context_error',
    'classify_interaction_error', 'classify_plan_error', 'classify_request_error',
    'classify_stage_error', 'classify_structured_attempt_error', 'classify_tool_response_error',
    'consume_client_close_error', 'error_label_from_failure', 'expiry_metadata', 'sanitize_error_label',
    'sanitize_error_type', 'sanitize_schema_loc', 'tick_obsolete_reason',
]
