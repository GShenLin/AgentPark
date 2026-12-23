"""Schema-grounded Pydantic ValidationError formatting for goal verification.

Every emitted path segment is verified against an allowlisted contract JSON schema.
Unknown field names, extra keys, raw model inputs, and unvetted validator strings
are never reflected.
"""
from __future__ import annotations

from collections.abc import Sequence
from functools import lru_cache
from typing import Any

from pydantic import ValidationError

MAX_VERIFICATION_ERROR_CHARS = 220
_MAX_SCANNED_VALIDATION_ERRORS = 128
_KNOWN_SPECIAL_TYPES = frozenset({
    'extra_forbidden',
    'string_too_long',
    'string_too_short',
    'too_long',
    'too_short',
    'value_error',
})
_TRUSTED_CTX_KEYS = frozenset({'error', 'max_length', 'min_length', 'actual_length'})

_KNOWN_CONTRACT_VALIDATOR_MESSAGES: dict[str, str] = {
    'Every visible_facts entry must be non-empty.': 'visible_facts entries must be non-empty',
    'goal_alignment must be non-empty.': 'goal_alignment must be non-empty',
    'Every cited_sources entry must be non-empty.': 'cited_sources entries must be non-empty',
    'cited_sources must not contain duplicates.': 'cited_sources must not contain duplicates',
    'A satisfied verdict must leave missing_or_contradicting empty.': 'satisfied verdict must leave missing_or_contradicting empty',
    'not_met and unknown verdicts must explain what is missing, contradicting, or uncertain.': 'not_met/unknown verdict requires missing_or_contradicting',
    'At most one post-release final evidence source may be marked is_final=True.': 'at most one final evidence source allowed',
    'cited_sources must reference source_ids present in available_sources.': 'cited_sources must reference available_sources',
    'verified=True requires status="verified" and verdict="satisfied".': 'verified=True requires status=verified and verdict=satisfied',
    'Goal verification requires released controls.': 'requires released controls',
    'verified=True requires visible_facts and goal_alignment.': 'verified=True requires visible_facts and goal_alignment',
    'verified=True cannot contain missing_or_contradicting details.': 'verified=True cannot include missing_or_contradicting',
    'verified=True requires a unique decoded post-release final_observation source.': 'verified=True requires unique decoded final_observation',
    'verified=True requires citing the unique final_observation source.': 'verified=True must cite final_observation',
    'status="verified" requires verified=True.': 'status=verified requires verified=True',
    'status="rejected" requires verdict="not_met".': 'status=rejected requires verdict=not_met',
    'status="rejected" requires visible_facts, goal_alignment, and missing_or_contradicting.': 'status=rejected requires facts, alignment, and missing detail',
    'status="rejected" requires cited_sources grounded in available_sources.': 'status=rejected requires grounded cited_sources',
    'status="unknown" requires verdict="unknown".': 'status=unknown requires verdict=unknown',
    'status="unknown" requires visible_facts, goal_alignment, and missing_or_contradicting.': 'status=unknown requires facts, alignment, and missing detail',
    'status="unknown" requires cited_sources grounded in available_sources.': 'status=unknown requires grounded cited_sources',
    'status=\'missing_evidence\' requires verdict="unverified".': 'unverified status requires verdict=unverified',
    'status=\'verification_failed\' requires verdict="unverified".': 'unverified status requires verdict=unverified',
    'status=\'verification_expired\' requires verdict="unverified".': 'unverified status requires verdict=unverified',
    'status=\'verification_cancelled\' requires verdict="unverified".': 'unverified status requires verdict=unverified',
    'status=\'skipped\' requires verdict="unverified".': 'unverified status requires verdict=unverified',
    'Only a post-release final_observation may be marked is_final=True.': 'only post-release final_observation may be is_final',
    'is_final=True requires explicit capture_stage="post_release_refresh".': 'is_final requires capture_stage=post_release_refresh',
    'is_final=True requires an explicit timebase ("run_elapsed_ms" or "session_ms").': 'is_final requires explicit timebase',
    'role="final_post_release" requires is_final=True.': 'role=final_post_release requires is_final=True',
    'In-play episode_frame samples are always historical_context with is_final=False.': 'episode_frame must be historical_context with is_final=False',
    'episode_frame capture_stage must be "episode_sample" or None.': 'invalid episode_frame capture_stage',
    'episode_frame requires timebase="session_ms" and frame_seq.': 'episode_frame requires session_ms and frame_seq',
    'session_ms timebase must not carry run_elapsed_ms.': 'session_ms must not carry run_elapsed_ms',
    'run_elapsed_ms timebase must not carry session_ms.': 'run_elapsed_ms must not carry session_ms',
    'image_size dimensions must be positive.': 'image_size dimensions must be positive',
}

_SIMPLE_TYPE_DESCRIPTIONS: dict[str, str] = {
    'json_invalid': 'invalid JSON payload',
    'missing': 'required field missing',
    'literal_error': 'invalid enum value',
    'enum': 'invalid enum value',
    'string_type': 'expected string',
    'string_pattern_mismatch': 'string pattern mismatch',
    'int_type': 'expected integer',
    'int_parsing': 'expected integer',
    'float_type': 'expected number',
    'float_parsing': 'expected number',
    'finite_number': 'expected finite number',
    'bool_type': 'expected boolean',
    'bool_parsing': 'expected boolean',
    'list_type': 'expected list',
    'dict_type': 'expected object',
    'model_type': 'expected object',
    'model_attributes_type': 'expected object',
    'tuple_type': 'expected tuple',
    'set_type': 'expected set',
    'none_required': 'expected null',
    'greater_than_equal': 'value out of range',
    'greater_than': 'value out of range',
    'less_than_equal': 'value out of range',
    'less_than': 'value out of range',
    'assertion_error': 'validation constraint failed',
    'frozen_field': 'field is immutable',
    'frozen_instance': 'object is immutable',
}


@lru_cache(maxsize=1)
def _goal_assessment_schema() -> dict[str, Any]:
    from .goal_contracts import GoalAssessment

    return GoalAssessment.model_json_schema()


@lru_cache(maxsize=1)
def _goal_record_schema() -> dict[str, Any]:
    from .goal_contracts import GoalVerificationRecord

    return GoalVerificationRecord.model_json_schema()


@lru_cache(maxsize=1)
def _evidence_source_schema() -> dict[str, Any]:
    from .goal_contracts import EvidenceSource

    return EvidenceSource.model_json_schema()


@lru_cache(maxsize=1)
def _labels_schema() -> dict[str, Any]:
    from .study import Labels

    return Labels.model_json_schema()


def _schema_for_title(title: Any) -> tuple[str | None, dict[str, Any] | None]:
    if type(title) is not str:
        return None, None
    if title == 'GoalAssessment':
        return 'GoalAssessment', _goal_assessment_schema()
    if title == 'GoalVerificationRecord':
        return 'GoalVerificationRecord', _goal_record_schema()
    if title == 'EvidenceSource':
        return 'EvidenceSource', _evidence_source_schema()
    if title == 'Labels':
        return 'Labels', _labels_schema()
    return None, None


def truncate_clean(text: str, limit: int = MAX_VERIFICATION_ERROR_CHARS) -> str:
    if len(text) <= limit:
        return text
    cutoff = text.rfind(' ', 0, limit - 3)
    head = text[:cutoff] if cutoff >= limit // 2 else text[:limit - 3]
    return f'{head.rstrip()}...'


def match_contract_validator_message(text: str) -> str | None:
    if type(text) is not str:
        return None
    return _KNOWN_CONTRACT_VALIDATOR_MESSAGES.get(text)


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


def _walk_verified_loc(schema: dict[str, Any] | None, loc: Sequence[Any]) -> tuple[str, bool]:
    if not loc:
        return '', True
    if schema is None:
        return '<unknown>', False
    defs = schema.get('$defs') if isinstance(schema.get('$defs'), dict) else {}
    current: list[Any] = [_deref_schema(schema, defs)]
    parts: list[str] = []
    for part in loc:
        expanded = _expand_union_branches(current, defs)
        if not expanded:
            parts.append('<unknown>')
            return '.'.join(parts), False
        if type(part) is int and part >= 0:
            array_nodes = [n for n in expanded if n.get('type') == 'array' or 'items' in n]
            if array_nodes and all('items' in n for n in array_nodes):
                parts[-1] = f'{parts[-1]}[{part}]' if parts else f'[{part}]'
                current = [_deref_schema(n['items'], defs) for n in array_nodes]
                continue
            parts.append('<unknown>')
            return '.'.join(parts), False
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
        return '.'.join(parts), False
    return '.'.join(parts), True


def _safe_nonneg_int(value: Any, *, max_val: int = 10_000_000) -> int | None:
    return value if type(value) is int and 0 <= value <= max_val else None


def _is_exact_builtin_container(value: Any) -> bool:
    t = type(value)
    return t is list or t is tuple or t is set or t is dict


def _is_exact_builtin_sequence(value: Any) -> bool:
    t = type(value)
    return t is tuple or t is list


def _extract_trusted_ctx(raw_ctx: Any) -> dict[str, Any]:
    if type(raw_ctx) is not dict:
        return {}
    trusted: dict[str, Any] = {}
    for key, value in raw_ctx.items():
        if type(key) is str and key in _TRUSTED_CTX_KEYS:
            trusted[key] = value
    return trusted


def _describe_pydantic_error(err: dict[str, Any], err_type: str) -> str:
    ctx = _extract_trusted_ctx(err.get('ctx'))
    raw_input = err.get('input')
    if err_type == 'string_too_long':
        max_len = _safe_nonneg_int(ctx.get('max_length'))
        if type(raw_input) is str and max_len is not None:
            actual = _safe_nonneg_int(len(raw_input))
            if actual is not None:
                return f'string too long ({actual}/{max_len})'
        return 'string too long'
    if err_type == 'string_too_short':
        min_len = _safe_nonneg_int(ctx.get('min_length'))
        if type(raw_input) is str and min_len is not None:
            actual = _safe_nonneg_int(len(raw_input))
            if actual is not None:
                return f'string too short ({actual}/{min_len})'
        return 'string too short'
    if err_type in ('too_long', 'too_short'):
        limit_key = 'max_length' if err_type == 'too_long' else 'min_length'
        limit_val = _safe_nonneg_int(ctx.get(limit_key))
        actual = _safe_nonneg_int(ctx.get('actual_length'))
        if actual is None and _is_exact_builtin_container(raw_input):
            actual = _safe_nonneg_int(len(raw_input))
        label = 'list too long' if err_type == 'too_long' else 'list too short'
        if actual is not None and limit_val is not None:
            return f'{label} ({actual}/{limit_val})'
        return label
    if err_type == 'value_error':
        inner = ctx.get('error')
        if type(inner) is ValueError:
            args = BaseException.args.__get__(inner, BaseException)
            if type(args) is tuple and len(args) == 1 and type(args[0]) is str:
                matched = match_contract_validator_message(args[0])
                if matched is not None:
                    return matched
        return 'validation constraint failed'
    simple = _SIMPLE_TYPE_DESCRIPTIONS.get(err_type)
    if simple is not None:
        return simple
    return 'invalid value'


def format_validation_error(exc: ValidationError, *, schema: dict[str, Any] | None = None) -> str:
    """Format a Pydantic ValidationError using only allowlisted schema paths and closed-set labels."""
    raw_title = ValidationError.title.__get__(exc, ValidationError)
    known_title, resolved_schema = _schema_for_title(raw_title)
    active_schema = schema if type(schema) is dict else resolved_schema
    prefix = f'{known_title} validation failed' if known_title else 'validation failed'

    all_errors = ValidationError.errors(exc)
    total_count = ValidationError.error_count(exc)
    items: list[tuple[str, int]] = []
    extra_counts: dict[str, int] = {}
    for err in all_errors[:_MAX_SCANNED_VALIDATION_ERRORS]:
        raw_type = err.get('type')
        err_type = (
            raw_type
            if type(raw_type) is str and (raw_type in _KNOWN_SPECIAL_TYPES or raw_type in _SIMPLE_TYPE_DESCRIPTIONS)
            else 'validation_error'
        )
        raw_loc = err.get('loc')
        loc_seq = raw_loc if _is_exact_builtin_sequence(raw_loc) else ()
        if err_type == 'extra_forbidden':
            parent, _ = _walk_verified_loc(active_schema, loc_seq[:-1]) if loc_seq else ('', True)
            extra_counts[parent] = extra_counts.get(parent, 0) + 1
            continue
        path, _ = _walk_verified_loc(active_schema, loc_seq)
        desc = _describe_pydantic_error(err, err_type)
        text = f'{path}: {desc}' if path else desc
        items.append((text, 1))

    for parent, count in extra_counts.items():
        noun = 'field' if count == 1 else 'fields'
        qty = '' if count == 1 else f'{count} '
        if not parent:
            items.append((f'{qty}extra top-level {noun} not permitted', count))
        else:
            items.append((f'{parent}: {qty}extra {noun} not permitted', count))

    if not items:
        return prefix

    included: list[str] = []
    represented = 0
    for text, weight in items:
        candidate_parts = [*included, text]
        remaining = max(0, total_count - (represented + weight))
        suffix = f' (+{remaining} more)' if remaining > 0 else ''
        candidate = f'{prefix}: {"; ".join(candidate_parts)}{suffix}'
        if len(candidate) <= MAX_VERIFICATION_ERROR_CHARS:
            included.append(text)
            represented += weight
        else:
            break
    if not included:
        return truncate_clean(f'{prefix}: {items[0][0]}', MAX_VERIFICATION_ERROR_CHARS)
    remaining = max(0, total_count - represented)
    suffix = f' (+{remaining} more)' if remaining > 0 else ''
    return truncate_clean(f'{prefix}: {"; ".join(included)}{suffix}', MAX_VERIFICATION_ERROR_CHARS)
