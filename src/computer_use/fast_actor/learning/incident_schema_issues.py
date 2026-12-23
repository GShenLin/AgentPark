"""Pure schema-grounded validation path sanitization and bounded issue extraction."""
from __future__ import annotations

from collections.abc import Sequence
from typing import Any, get_args

from pydantic import ValidationError
from pydantic_core import ErrorType

MAX_DIAGNOSTIC_ISSUES = 8
MAX_SCANNED_VALIDATION_ERRORS = 256

_KNOWN_PYDANTIC_ERROR_TYPES: frozenset[str] = frozenset(
    item for item in get_args(ErrorType) if isinstance(item, str)
)

_KNOWN_VALIDATOR_REASONS: dict[str, str] = {
    'A visual example must have positive area.': 'non_positive_area',
    'Only color_cluster takes a hue.': 'hue_method_mismatch',
    'Every visible object needs a box. Resource losses have no box.': 'object_box_method_mismatch',
    'The prediction must precede contact.': 'example_not_before_contact',
    'Choose distinct compatible controls for a counter beat.': 'incompatible_counter_chord',
}


def bound_issues(
    raw_items: Sequence[tuple[str, str, str | None]],
    *,
    total_count: int | None = None,
    scan_truncated: bool = False,
    limit: int = MAX_DIAGNOSTIC_ISSUES,
) -> tuple[list[dict[str, str]], int, bool]:
    """Deduplicate and cap structured diagnostic issues while preserving the raw error count."""
    issues: list[dict[str, str]] = []
    seen: set[tuple[str, str, str | None]] = set()
    truncated = scan_truncated
    for path, issue_type, reason in raw_items:
        key = (path, issue_type, reason)
        if key in seen:
            continue
        seen.add(key)
        if len(issues) >= limit:
            truncated = True
            continue
        entry = {'path': path, 'type': issue_type}
        if reason is not None:
            entry['reason'] = reason
        issues.append(entry)
    count = total_count if total_count is not None else len(raw_items)
    return issues, count, truncated


def _safe_pydantic_error_type(raw_type: Any) -> str:
    """Allow only closed-set built-in Pydantic core error types; never echo custom error identifiers."""
    if isinstance(raw_type, str) and raw_type in _KNOWN_PYDANTIC_ERROR_TYPES:
        return raw_type
    return 'unknown_error'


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


def sanitize_schema_loc(schema: dict[str, Any], loc: Sequence[Any]) -> str:
    """Resolve a Pydantic error loc strictly against known schema properties, redacting unknown keys."""
    if not loc:
        return '<root>'
    defs = schema.get('$defs') if isinstance(schema.get('$defs'), dict) else {}
    current: list[Any] = [_deref_schema(schema, defs)]
    parts: list[str] = []
    for part in loc:
        expanded = _expand_union_branches(current, defs)
        if not expanded:
            parts.append('<unknown>')
            break
        if type(part) is int and part >= 0:
            array_nodes = [n for n in expanded if n.get('type') == 'array' or 'items' in n]
            if array_nodes and all('items' in n for n in array_nodes):
                if parts:
                    parts[-1] = f'{parts[-1]}[{part}]'
                else:
                    parts.append(f'[{part}]')
                current = [_deref_schema(n['items'], defs) for n in array_nodes]
                continue
            parts.append('<unknown>')
            break
        if isinstance(part, str):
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


def _known_validator_reason(err: dict[str, Any], err_type: str) -> str | None:
    if err_type != 'value_error':
        return None
    ctx = err.get('ctx')
    if not isinstance(ctx, dict):
        return None
    inner = ctx.get('error')
    if not isinstance(inner, ValueError):
        return None
    return _KNOWN_VALIDATOR_REASONS.get(str(inner))


def extract_validation_issues(
    exc: ValidationError,
    schema: dict[str, Any],
    *,
    raw_errors: Sequence[Any] | None = None,
) -> tuple[list[dict[str, str]], int, bool]:
    """Extract bounded, known-path validation issues using raw error sequence length."""
    all_errors = exc.errors() if raw_errors is None else raw_errors
    if not isinstance(all_errors, (list, tuple)):
        raise TypeError('ValidationError.errors() must return a sequence.')
    total_count = len(all_errors)
    scan_truncated = total_count > MAX_SCANNED_VALIDATION_ERRORS
    parsed: list[tuple[str, str, str | None]] = []
    for err in all_errors[:MAX_SCANNED_VALIDATION_ERRORS]:
        if not isinstance(err, dict):
            parsed.append(('<unknown>', 'unknown_error', None))
            continue
        loc = err.get('loc')
        loc_seq = loc if isinstance(loc, (tuple, list)) else ()
        path = sanitize_schema_loc(schema, loc_seq)
        err_type = _safe_pydantic_error_type(err.get('type'))
        reason = _known_validator_reason(err, err_type)
        parsed.append((path, err_type, reason))
    return bound_issues(parsed, total_count=total_count, scan_truncated=scan_truncated)
