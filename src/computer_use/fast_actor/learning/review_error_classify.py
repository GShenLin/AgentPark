"""Pure, bounded, schema-grounded validation error classification for whole-round reviews.

Synthesizes validation diagnostics strictly from allowlisted schema paths,
verified standard Pydantic Core v2 error types, static validator reason prefixes,
and bounded integers. Unknown keys, custom plugin error labels, raw values, and
unvetted messages are never reflected.
"""
from __future__ import annotations

from collections.abc import Sequence
from functools import lru_cache
from typing import Any

from pydantic import ValidationError

from ..structured_review_trace import safe_exception_name

MAX_DIAGNOSTIC_ISSUES = 8
MAX_SCANNED_VALIDATION_ERRORS = 256

# Closed-set allowlist of standard Pydantic Core v2 error types (never echoes custom labels).
_STANDARD_PYDANTIC_ERROR_TYPES: dict[str, str] = {
    t: t for t in (
        'arguments_type assertion_error bool_parsing bool_type bytes_invalid_encoding bytes_too_long '
        'bytes_too_short bytes_type callable_type complex_str_parsing complex_type dataclass_exact_type '
        'dataclass_type date_from_datetime_inexact date_from_datetime_parsing date_future date_parsing '
        'date_past date_type datetime_from_date_parsing datetime_future datetime_object_invalid '
        'datetime_parsing datetime_past datetime_type decimal_max_digits decimal_max_places '
        'decimal_parsing decimal_type decimal_whole_digits default_factory_not_called dict_type enum '
        'extra_forbidden finite_number float_parsing float_type frozen_field frozen_instance '
        'frozen_set_type get_attribute_error greater_than greater_than_equal int_from_float int_parsing '
        'int_parsing_size int_type invalid_key is_instance_of is_subclass_of iterable_type '
        'iteration_error json_invalid json_type less_than less_than_equal list_type literal_error '
        'mapping_type missing missing_argument missing_keyword_only_argument '
        'missing_positional_only_argument missing_sentinel_error model_attributes_type model_type '
        'multiple_argument_values multiple_of needs_python_object no_such_attribute none_required '
        'recursion_loop set_item_not_hashable set_type string_not_ascii string_pattern_mismatch '
        'string_sub_type string_too_long string_too_short string_type string_unicode '
        'time_delta_parsing time_delta_type time_parsing time_type timezone_aware timezone_naive '
        'timezone_offset too_long too_short tuple_type unexpected_keyword_argument '
        'unexpected_positional_argument union_tag_invalid union_tag_not_found url_parsing url_scheme '
        'url_syntax_violation url_too_long url_type uuid_parsing uuid_type uuid_version value_error'
    ).split()
}

_KNOWN_VALIDATOR_PREFIXES: tuple[tuple[str, str], ...] = (
    ('A sequence requires distinct, ordered evidence frames', 'non_ordered_encounter'),
    ('terminal_evidence.visible_fact must be non-empty.', 'empty_visible_fact'),
    ('terminal_evidence.frame is required when source="displayed_frame".', 'missing_terminal_frame'),
    ('terminal_evidence.frame must be null when source=', 'unexpected_terminal_frame'),
    ('terminal_evidence.state="visible_defeat" requires source="displayed_frame"', 'ungrounded_visible_defeat'),
    ('outcome="defeat" requires terminal_evidence.state="visible_defeat"', 'ungrounded_defeat_outcome'),
    ('terminal_evidence.state="visible_defeat" requires outcome="defeat"', 'mismatched_visible_defeat_outcome'),
    ('terminal_evidence.source="actor_claim_only" cannot certify', 'actor_claim_cannot_certify_outcome'),
    ('terminal_evidence.state="ambiguous" requires outcome="uncertain"', 'mismatched_ambiguous_outcome'),
    ('Inconsistent outcome=', 'inconsistent_terminal_outcome'),
    ('A visual example must have positive area.', 'non_positive_area'),
    ('Only color_cluster takes a hue.', 'hue_method_mismatch'),
    ('Every visible object needs a box. Resource losses have no box.', 'object_box_method_mismatch'),
    ('The prediction must precede contact.', 'example_not_before_contact'),
    ('Choose distinct compatible controls for a counter beat.', 'incompatible_counter_chord'),
    ('Choose distinct compatible controls for a fallback chord.', 'incompatible_fallback_chord'),
    ('earliest_ms must be at least latest_ms.', 'invalid_counter_window'),
    ('First counter beat must start at at_ms=0.', 'counter_first_beat_nonzero'),
    ('Use distinct meter observations.', 'duplicate_meter_frames'),
)

_ISSUE_TYPE_TO_REASON: dict[str, str] = {
    'json_invalid': 'invalid_json',
    'extra_forbidden': 'extra_field_forbidden',
    'missing': 'missing_required_field',
    'string_too_long': 'string_too_long',
    'string_too_short': 'string_too_short',
    'too_long': 'list_too_long',
    'too_short': 'list_too_short',
    'literal_error': 'invalid_literal',
    'enum': 'invalid_enum',
}


@lru_cache(maxsize=1)
def assessment_schema() -> dict[str, Any]:
    from .review import Assessment
    return Assessment.model_json_schema()


@lru_cache(maxsize=1)
def debrief_schema() -> dict[str, Any]:
    from .contracts import Debrief
    return Debrief.model_json_schema()


@lru_cache(maxsize=1)
def identification_schema() -> dict[str, Any]:
    from .meter_review import Identification
    return Identification.model_json_schema()


@lru_cache(maxsize=1)
def labels_schema() -> dict[str, Any]:
    from .study import Labels
    return Labels.model_json_schema()


def safe_error_type(raw_type: Any) -> str:
    """Permit only verified standard Pydantic Core error types; redact custom/unvetted types."""
    if type(raw_type) is str:
        return _STANDARD_PYDANTIC_ERROR_TYPES.get(raw_type, 'validation_error')
    return 'validation_error'


def match_validator_message(text: str) -> str | None:
    if 'requires terminal_evidence.source="displayed_frame" citing a displayed frame.' in text:
        return 'ungrounded_progress_outcome'
    for prefix, reason in _KNOWN_VALIDATOR_PREFIXES:
        if text.startswith(prefix):
            return reason
    return None


def _deref_schema(node: Any, defs: dict[str, Any]) -> Any:
    seen: set[str] = set()
    while isinstance(node, dict) and isinstance(node.get('$ref'), str):
        ref = node['$ref']
        if not ref.startswith('#/$defs/') or ref in seen:
            break
        seen.add(ref)
        target = defs.get(ref.split('/')[-1])
        if target is None:
            break
        node = target
    return node


def _expand_union_branches(nodes: list[Any], defs: dict[str, Any]) -> list[dict[str, Any]]:
    expanded: list[dict[str, Any]] = []
    for raw in nodes:
        node = _deref_schema(raw, defs)
        if not isinstance(node, dict):
            continue
        branches = node.get('anyOf') if isinstance(node.get('anyOf'), list) else node.get('oneOf')
        if isinstance(branches, list):
            expanded.extend(_expand_union_branches(branches, defs))
        else:
            expanded.append(node)
    return expanded


def sanitize_schema_loc(
    schema: dict[str, Any],
    loc: Sequence[Any],
    *,
    error_type: str | None = None,
) -> str:
    """Resolve a Pydantic error loc strictly against known schema properties, redacting unknown keys."""
    if not loc:
        return '<root>'
    defs = schema.get('$defs') if isinstance(schema.get('$defs'), dict) else {}
    current: list[Any] = [_deref_schema(schema, defs)]
    parts: list[str] = []
    last_idx = len(loc) - 1
    for idx, part in enumerate(loc):
        if error_type == 'extra_forbidden' and idx == last_idx:
            parts.append('<unknown>')
            break
        expanded = _expand_union_branches(current, defs)
        if not expanded:
            parts.append('<unknown>')
            break
        if type(part) is int and 0 <= part <= 10_000:
            array_nodes = [n for n in expanded if n.get('type') == 'array' or 'items' in n]
            if array_nodes and all('items' in n for n in array_nodes):
                parts[-1] = f'{parts[-1]}[{part}]' if parts else f'[{part}]'
                current = [_deref_schema(n['items'], defs) for n in array_nodes]
                continue
            parts.append('<unknown>')
            break
        if type(part) is str:
            object_nodes = [
                n for n in expanded
                if n.get('type') == 'object' or isinstance(n.get('properties'), dict)
            ]
            matched = [
                n['properties'][part]
                for n in object_nodes
                if isinstance(n.get('properties'), dict) and part in n['properties']
            ]
            if matched:
                parts.append(part)
                current = [_deref_schema(m, defs) for m in matched]
                continue
            titled = [n for n in expanded if len(expanded) > 1 and n.get('title') == part]
            if titled:
                current = titled
                continue
        parts.append('<unknown>')
        break
    return '.'.join(parts) if parts else '<root>'


def _known_validator_reason(
    err: dict[str, Any],
    err_type: str,
    diag_errors: list[dict[str, str]],
) -> str | None:
    if err_type != 'value_error':
        return None
    ctx = err.get('ctx')
    inner = ctx.get('error') if isinstance(ctx, dict) else None
    if not isinstance(inner, ValueError):
        return None
    try:
        return match_validator_message(str(inner))
    except Exception as diag_exc:
        diag_errors.append({'stage': 'validator_message', 'error_type': safe_exception_name(diag_exc)})
        return None


def _length_bounds(err: dict[str, Any], err_type: str) -> dict[str, int]:
    """Extract bounded numeric actual/limit lengths only for applicable length constraint errors."""
    ctx = err.get('ctx') if isinstance(err.get('ctx'), dict) else {}
    raw_input = err.get('input')
    out: dict[str, int] = {}
    if err_type in ('string_too_long', 'string_too_short'):
        if type(raw_input) is str:
            out['actual_length'] = len(raw_input)
        limit_key = 'max_length' if err_type == 'string_too_long' else 'min_length'
    elif err_type in ('too_long', 'too_short'):
        actual = ctx.get('actual_length')
        if type(actual) is int and 0 <= actual <= 10_000_000:
            out['actual_length'] = actual
        elif isinstance(raw_input, (list, tuple, set, dict)):
            out['actual_length'] = len(raw_input)
        limit_key = 'max_length' if err_type == 'too_long' else 'min_length'
    else:
        return out
    limit_val = ctx.get(limit_key)
    if type(limit_val) is int and 0 <= limit_val <= 10_000_000:
        out[limit_key] = limit_val
    return out


def bound_issue_dicts(
    raw_issues: Sequence[dict[str, Any]],
    *,
    total_count: int | None = None,
    scan_truncated: bool = False,
    limit: int = MAX_DIAGNOSTIC_ISSUES,
) -> tuple[list[dict[str, Any]], int, bool]:
    issues: list[dict[str, Any]] = []
    seen: set[tuple[Any, ...]] = set()
    truncated = scan_truncated
    for item in raw_issues:
        key = (
            item.get('path'), item.get('type'), item.get('reason'),
            item.get('actual_length'), item.get('max_length'), item.get('min_length'),
        )
        if key in seen:
            continue
        seen.add(key)
        if len(issues) >= limit:
            truncated = True
            continue
        issues.append(dict(item))
    return issues, (total_count if total_count is not None else len(raw_issues)), truncated


def classify_validation_error(
    exc: ValidationError,
    schema: dict[str, Any],
    *,
    stage: str = 'schema_validation',
) -> dict[str, Any]:
    """Extract bounded, schema-grounded validation issues strictly from exc.errors()."""
    try:
        all_errors = exc.errors()
    except Exception as diag_exc:
        return {
            'stage': stage,
            'kind': 'validation_error',
            'error_type': 'ValidationError',
            'reason': 'schema_constraint_violation',
            'diagnostic_errors': [{'stage': 'validation_extract', 'error_type': safe_exception_name(diag_exc)}],
        }
    if not isinstance(all_errors, (list, tuple)):
        return {
            'stage': stage,
            'kind': 'validation_error',
            'error_type': 'ValidationError',
            'reason': 'schema_constraint_violation',
            'diagnostic_errors': [{'stage': 'validation_extract', 'error_type': 'TypeError'}],
        }
    total_count = len(all_errors)
    scan_truncated = total_count > MAX_SCANNED_VALIDATION_ERRORS
    parsed: list[dict[str, Any]] = []
    diag_errors: list[dict[str, str]] = []
    for err in all_errors[:MAX_SCANNED_VALIDATION_ERRORS]:
        if not isinstance(err, dict):
            continue
        err_type = safe_error_type(err.get('type'))
        raw_loc = err.get('loc')
        loc_seq = raw_loc if isinstance(raw_loc, (tuple, list)) else ()
        entry: dict[str, Any] = {
            'path': sanitize_schema_loc(schema, loc_seq, error_type=err_type),
            'type': err_type,
        }
        reason = _known_validator_reason(err, err_type, diag_errors)
        if reason is not None:
            entry['reason'] = reason
        entry.update(_length_bounds(err, err_type))
        parsed.append(entry)
    issues, count, truncated = bound_issue_dicts(
        parsed, total_count=total_count, scan_truncated=scan_truncated,
    )
    primary_reason = 'schema_constraint_violation'
    if issues:
        first = issues[0]
        primary_reason = first.get('reason') or _ISSUE_TYPE_TO_REASON.get(first['type'], 'schema_constraint_violation')
    out: dict[str, Any] = {
        'stage': stage,
        'kind': 'validation_error',
        'error_type': 'ValidationError',
        'reason': primary_reason,
        'error_count': count,
        'issues': issues,
    }
    if truncated:
        out['truncated'] = True
    if diag_errors:
        out['diagnostic_errors'] = diag_errors[:MAX_DIAGNOSTIC_ISSUES]
    return out
