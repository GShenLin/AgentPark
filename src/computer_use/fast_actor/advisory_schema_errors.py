"""Allowlisted schema-grounded Pydantic ValidationError formatting for ParallelAdvisor.

Only static schemas of advisory response contracts (Advice, EffectReview,
ControlReview), verified schema paths, closed-set Pydantic error labels, and
bounded counts are emitted. Unknown keys, custom Pydantic error codes, model
inputs, and unvetted validator strings are never reflected.
"""
from __future__ import annotations

from collections.abc import Sequence
from functools import lru_cache
from typing import Any

from pydantic import ValidationError

MAX_ADVISORY_ERROR_CHARS = 200
_MAX_SCANNED_VALIDATION_ERRORS = 64
_MAX_INDEX_VALUE = 9999
_MAX_BOUND_VALUE = 100_000


def _is_exact_builtin_container(value: Any) -> bool:
    cls = type(value)
    return cls is list or cls is tuple or cls is set or cls is frozenset or cls is dict


def _is_exact_loc_seq(value: Any) -> bool:
    cls = type(value)
    return cls is tuple or cls is list

_SIMPLE_PYDANTIC_ERROR_LABELS: dict[str, str] = {
    'json_invalid': 'invalid JSON payload',
    'missing': 'required field missing',
    'literal_error': 'invalid enum value',
    'enum': 'invalid enum value',
    'string_type': 'expected string',
    'string_pattern_mismatch': 'string pattern mismatch',
    'int_type': 'expected integer',
    'int_parsing': 'expected integer',
    'int_from_float': 'expected integer',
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
    'none_required': 'expected null',
    'union_tag_invalid': 'invalid variant tag',
    'union_tag_not_found': 'missing variant tag',
    'greater_than_equal': 'value out of range',
    'greater_than': 'value out of range',
    'less_than_equal': 'value out of range',
    'less_than': 'value out of range',
    'multiple_of': 'value out of range',
    'value_error': 'validation constraint failed',
    'assertion_error': 'validation constraint failed',
}


def truncate_advisory_error(text: str, limit: int = MAX_ADVISORY_ERROR_CHARS) -> str:
    if len(text) <= limit:
        return text
    cutoff = text.rfind(' ', 0, limit - 3)
    head = text[:cutoff] if cutoff >= limit // 2 else text[:limit - 3]
    return f'{head.rstrip()}...'


@lru_cache(maxsize=1)
def _advice_schema() -> dict[str, Any]:
    from .advice_contracts import Advice

    return Advice.model_json_schema()


@lru_cache(maxsize=1)
def _effect_review_schema() -> dict[str, Any]:
    from .progress import EffectReview

    return EffectReview.model_json_schema()


@lru_cache(maxsize=1)
def _control_review_schema() -> dict[str, Any]:
    from .learning.bindings import ControlReview

    return ControlReview.model_json_schema()


def _advisory_schema_for_title(title: Any) -> tuple[str | None, dict[str, Any] | None]:
    if type(title) is not str:
        return None, None
    if title == 'Advice':
        return 'Advice', _advice_schema()
    if title == 'EffectReview':
        return 'EffectReview', _effect_review_schema()
    if title == 'ControlReview':
        return 'ControlReview', _control_review_schema()
    return None, None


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
        return '', False
    defs = schema.get('$defs') if isinstance(schema.get('$defs'), dict) else {}
    current: list[Any] = [_deref_schema(schema, defs)]
    parts: list[str] = []
    for part in loc:
        expanded = _expand_union_branches(current, defs)
        if not expanded:
            return '', False
        if type(part) is int and 0 <= part <= _MAX_INDEX_VALUE:
            array_nodes = [n for n in expanded if n.get('type') == 'array' or 'items' in n]
            if array_nodes and all('items' in n for n in array_nodes):
                parts[-1] = f'{parts[-1]}[{part}]' if parts else f'[{part}]'
                current = [_deref_schema(n['items'], defs) for n in array_nodes]
                continue
            return '', False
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
        return '', False
    return '.'.join(parts), True


def _describe_pydantic_error(err: dict[str, Any]) -> str:
    err_type = err.get('type')
    if type(err_type) is not str:
        return 'invalid value'
    raw_ctx = err.get('ctx')
    ctx = raw_ctx if type(raw_ctx) is dict else {}
    raw_input = err.get('input')

    if err_type == 'string_too_long':
        max_len = ctx.get('max_length')
        if type(raw_input) is str and type(max_len) is int and 0 <= max_len <= _MAX_BOUND_VALUE:
            return f'string too long ({len(raw_input)}/{max_len})'
        return 'string too long'
    if err_type == 'string_too_short':
        min_len = ctx.get('min_length')
        if type(raw_input) is str and type(min_len) is int and 0 <= min_len <= _MAX_BOUND_VALUE:
            return f'string too short ({len(raw_input)}/{min_len})'
        return 'string too short'
    if err_type in ('too_long', 'too_short'):
        limit_key = 'max_length' if err_type == 'too_long' else 'min_length'
        limit_val = ctx.get(limit_key)
        label = 'list too long' if err_type == 'too_long' else 'list too short'
        if _is_exact_builtin_container(raw_input) and type(limit_val) is int and 0 <= limit_val <= _MAX_BOUND_VALUE:
            actual = ctx.get('actual_length')
            if type(actual) is not int:
                actual = len(raw_input)
            if 0 <= actual <= _MAX_BOUND_VALUE:
                return f'{label} ({actual}/{limit_val})'
        return label

    return _SIMPLE_PYDANTIC_ERROR_LABELS.get(err_type, 'invalid value')


def format_advisory_validation_error(exc: ValidationError) -> str:
    """Format a Pydantic ValidationError strictly from allowlisted advisory schemas and closed labels."""
    try:
        known_title, schema = _advisory_schema_for_title(exc.title)
        all_errors = exc.errors()
        total_count = exc.error_count()
    except Exception:
        return 'ValidationError: structured validation failed'

    if type(all_errors) is not list:
        return 'ValidationError: structured validation failed'
    if type(total_count) is not int or total_count < 0:
        total_count = len(all_errors)

    prefix = f'ValidationError: {known_title} validation failed' if known_title else 'ValidationError: validation failed'
    items: list[tuple[str, int]] = []
    extra_counts: dict[str, int] = {}

    for err in all_errors[:_MAX_SCANNED_VALIDATION_ERRORS]:
        if type(err) is not dict:
            items.append(('invalid value', 1))
            continue
        raw_loc = err.get('loc')
        loc_seq = raw_loc if _is_exact_loc_seq(raw_loc) else ()
        raw_err_type = err.get('type')
        if type(raw_err_type) is str and raw_err_type == 'extra_forbidden':
            parent, ok = _walk_verified_loc(schema, loc_seq[:-1]) if loc_seq else ('', True)
            parent_key = parent if ok else ''
            extra_counts[parent_key] = extra_counts.get(parent_key, 0) + 1
            continue
        path, ok = _walk_verified_loc(schema, loc_seq)
        desc = _describe_pydantic_error(err)
        text = f'{path}: {desc}' if (ok and path) else desc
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
        if len(candidate) <= MAX_ADVISORY_ERROR_CHARS:
            included.append(text)
            represented += weight
        else:
            break
    if not included:
        return truncate_advisory_error(f'{prefix}: {items[0][0]}', MAX_ADVISORY_ERROR_CHARS)
    remaining = max(0, total_count - represented)
    suffix = f' (+{remaining} more)' if remaining > 0 else ''
    return truncate_advisory_error(f'{prefix}: {"; ".join(included)}{suffix}', MAX_ADVISORY_ERROR_CHARS)
