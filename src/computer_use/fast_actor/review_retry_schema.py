"""Schema introspection and trusted-provenance helpers for structured review retries."""
from __future__ import annotations

import json
import re
from typing import Any

_SAFE_PROTOCOL_KEY_RE = re.compile(r'^[a-z][a-z0-9_]{0,63}$')


def _has_explicit_max_length_note(desc: str, max_len: int) -> bool:
    """Return True only when `desc` already states `max_len` as an explicit character limit."""
    return bool(
        re.search(
            rf'(?i)(?:\b(?:max(?:imum)?|at\s+most)\s+{max_len}\s+char(?:s|acters?)?\b|<=\s*{max_len}\s*char(?:s|acters?)?\b)',
            desc,
        )
    )


def annotate_string_max_lengths(node: Any) -> None:
    """Expose maxLength explicitly in string descriptions so non-strict providers see limits on attempt 0."""
    if isinstance(node, dict):
        if list(node) == ['$ref']:
            return
        raw_type = node.get('type')
        is_str = raw_type == 'string' or (isinstance(raw_type, list) and 'string' in raw_type)
        max_len = node.get('maxLength')
        if is_str and isinstance(max_len, int):
            desc = str(node.get('description') or '').strip()
            if not _has_explicit_max_length_note(desc, max_len):
                note = f'Max {max_len} chars.'
                node['description'] = f'{desc} {note}' if desc else note
        for value in node.values():
            annotate_string_max_lengths(value)
    elif isinstance(node, list):
        for value in node:
            annotate_string_max_lengths(value)


def format_error_loc(loc: tuple[Any, ...]) -> str:
    parts: list[str] = []
    for part in loc:
        if isinstance(part, int):
            if parts:
                parts[-1] = f'{parts[-1]}[{part}]'
            else:
                parts.append(f'[{part}]')
        else:
            parts.append(str(part))
    return '.'.join(parts)


def parse_json_object(raw: Any) -> dict[str, Any] | None:
    """Safely parse a JSON object without crashing on malformed or deeply nested inputs."""
    if not isinstance(raw, str) or not raw.lstrip().startswith('{'):
        return None
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError, RecursionError):
        return None
    return parsed if isinstance(parsed, dict) else None


def extract_known_input_keys(prompt_text: str) -> frozenset[str]:
    """Extract clean top-level protocol keys when the caller's prompt_text is a JSON object."""
    parsed = parse_json_object(prompt_text)
    if parsed is None:
        return frozenset()
    return frozenset(
        key for key in parsed
        if isinstance(key, str) and _SAFE_PROTOCOL_KEY_RE.fullmatch(key)
    )


def deref_schema(node: Any, defs: dict[str, Any]) -> Any:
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


def expand_union_branches(nodes: list[Any], defs: dict[str, Any]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for raw in nodes:
        node = deref_schema(raw, defs)
        if not isinstance(node, dict):
            continue
        branches = node.get('anyOf') if isinstance(node.get('anyOf'), list) else node.get('oneOf')
        if isinstance(branches, list):
            out.extend(expand_union_branches(branches, defs))
        else:
            out.append(node)
    return out


def resolve_trusted_loc(
    parameters: dict[str, Any],
    loc: tuple[Any, ...],
) -> tuple[tuple[str | int, ...], bool]:
    """Walk `loc` against the trusted tool schema and return `(verified_prefix, fully_matched)`."""
    defs = parameters.get('$defs', {})
    current: list[Any] = [deref_schema(parameters, defs)]
    verified: list[str | int] = []
    for part in loc:
        expanded = expand_union_branches(current, defs)
        if not expanded:
            return tuple(verified), False
        if isinstance(part, int) and not isinstance(part, bool):
            array_nodes = [n for n in expanded if n.get('type') == 'array' or 'items' in n]
            item_nodes = [deref_schema(n['items'], defs) for n in array_nodes if 'items' in n]
            if not array_nodes:
                return tuple(verified), False
            verified.append(part)
            current = item_nodes
            continue
        if not isinstance(part, str):
            return tuple(verified), False
        titled = [n for n in expanded if n.get('title') == part]
        if len(titled) == 1 and len(expanded) > 1:
            verified.append(part)
            current = titled
            continue
        object_nodes = [
            n for n in expanded
            if n.get('type') == 'object' or isinstance(n.get('properties'), dict)
        ]
        matching = [
            deref_schema(n['properties'][part], defs)
            for n in object_nodes
            if isinstance(n.get('properties'), dict) and part in n['properties']
        ]
        if not matching:
            return tuple(verified), False
        verified.append(part)
        current = matching
    return tuple(verified), True


def resolve_schema_candidates(parameters: dict[str, Any], loc: tuple[Any, ...]) -> list[dict[str, Any]]:
    """Resolve all matching schema nodes for `loc` without guessing from mismatched union branches."""
    defs = parameters.get('$defs', {})
    current: list[Any] = [deref_schema(parameters, defs)]
    for part in loc:
        expanded = expand_union_branches(current, defs)
        if not expanded:
            return []
        if isinstance(part, int) and not isinstance(part, bool):
            array_nodes = [n for n in expanded if n.get('type') == 'array' or 'items' in n]
            if not array_nodes or any('items' not in n for n in array_nodes):
                return []
            current = [deref_schema(n['items'], defs) for n in array_nodes]
            continue
        titled = [n for n in expanded if n.get('title') == part]
        if len(titled) == 1 and len(expanded) > 1:
            current = titled
            continue
        object_nodes = [
            n for n in expanded
            if n.get('type') == 'object' or isinstance(n.get('properties'), dict)
        ]
        if not object_nodes:
            return []
        if any(not isinstance(n.get('properties'), dict) or part not in n['properties'] for n in object_nodes):
            return []
        current = [deref_schema(n['properties'][part], defs) for n in object_nodes]
    return [n for n in (deref_schema(c, defs) for c in current) if isinstance(n, dict)]


def allowed_object_keys(parameters: dict[str, Any], loc: tuple[Any, ...]) -> list[str]:
    """Return unanimous allowed property names for a schema-verified object path, or [] if ambiguous."""
    defs = parameters.get('$defs', {})
    candidates = resolve_schema_candidates(parameters, loc)
    expanded = expand_union_branches(candidates, defs)
    if not expanded:
        return []
    key_sets: set[frozenset[str]] = set()
    for node in expanded:
        props = node.get('properties')
        if not isinstance(props, dict) or not props:
            return []
        key_sets.add(frozenset(str(k) for k in props.keys()))
    if len(key_sets) != 1:
        return []
    return sorted(next(iter(key_sets)))


def allowed_enum_values(parameters: dict[str, Any], loc: tuple[Any, ...]) -> list[Any]:
    """Return unanimous schema enum/const values for a schema-verified field path, or [] if unavailable."""
    defs = parameters.get('$defs', {})
    candidates = resolve_schema_candidates(parameters, loc)
    if not candidates:
        return []
    value_sets: set[tuple[Any, ...]] = set()
    for cand in candidates:
        expanded = expand_union_branches([cand], defs)
        vals: list[Any] = []
        for node in expanded:
            if isinstance(node.get('enum'), list):
                vals.extend(node['enum'])
            elif 'const' in node:
                vals.append(node['const'])
            elif node.get('type') == 'null':
                vals.append(None)
            else:
                return []
        if not vals:
            return []
        deduped = tuple(dict.fromkeys(vals))
        value_sets.add(deduped)
    if len(value_sets) != 1:
        return []
    return list(next(iter(value_sets)))


def schema_type_label(node: Any, defs: dict[str, Any]) -> str:
    node = deref_schema(node, defs)
    if not isinstance(node, dict):
        return ''
    if isinstance(node.get('anyOf'), list):
        labels: list[str] = []
        for branch in node['anyOf']:
            label = schema_type_label(branch, defs)
            if label and label not in labels:
                labels.append(label)
        return ' | '.join(labels)
    raw_type = node.get('type')
    if isinstance(raw_type, list):
        return ' | '.join(str(t) for t in raw_type)
    if raw_type == 'array':
        item_label = schema_type_label(node.get('items'), defs)
        return f'array<{item_label}>' if item_label else 'array'
    if isinstance(raw_type, str):
        return raw_type
    return ''


def describe_field_candidates(candidates: list[dict[str, Any]], defs: dict[str, Any]) -> tuple[str, str]:
    """Return unanimous (type_label, description) across all matching branches, or empty if ambiguous."""
    if not candidates:
        return '', ''
    type_labels = {schema_type_label(c, defs) for c in candidates}
    type_label = next(iter(type_labels)) if len(type_labels) == 1 else ''
    descriptions = {str(c.get('description') or '').strip() for c in candidates}
    description = next(iter(descriptions)) if len(descriptions) == 1 else ''
    return type_label, description
