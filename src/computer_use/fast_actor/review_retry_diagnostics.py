"""Trusted allowlist diagnostics for tool-response and Pydantic schema validation retries."""
from __future__ import annotations

import re
from typing import Any

from .review_retry_schema import allowed_enum_values

_STATIC_TYPE_MESSAGES: dict[str, str] = {
    'int_type': 'Input should be a valid integer',
    'int_parsing': 'Input should be a valid integer',
    'int_from_float': 'Input should be a valid integer',
    'float_type': 'Input should be a valid number',
    'float_parsing': 'Input should be a valid number',
    'finite_number': 'Input should be a finite number',
    'bool_type': 'Input should be a valid boolean',
    'bool_parsing': 'Input should be a valid boolean',
    'string_type': 'Input should be a valid string',
    'string_pattern_mismatch': 'String does not match the required pattern',
    'list_type': 'Input should be a valid list',
    'dict_type': 'Input should be a valid object',
    'model_type': 'Input should be a valid object',
    'none_required': 'Input should be null',
    'union_tag_invalid': 'Input tag does not match any allowed variant',
    'union_tag_not_found': 'Input is missing its required variant tag',
}

_KNOWN_STATIC_VALIDATOR_MESSAGES: frozenset[str] = frozenset({
    'A visual example must have positive area.',
    'Only color_cluster takes a hue.',
    'Every visible object needs a box. Resource losses have no box.',
    'The prediction must precede contact.',
    'terminal_evidence.visible_fact must be non-empty.',
    'terminal_evidence.frame is required when source="displayed_frame".',
    'terminal_evidence.state="visible_defeat" requires source="displayed_frame" '
    'citing a displayed frame directly showing defeat; Actor claims or telemetry alone never prove defeat.',
    'outcome="defeat" requires terminal_evidence.state="visible_defeat" with '
    'source="displayed_frame" citing a displayed frame; use outcome="uncertain" for '
    'ongoing/cutoff/ambiguous/Actor-claimed endings or outcome="voluntary_release" for intentional review releases.',
    'Every visible_facts entry must be non-empty.',
    'goal_alignment must be non-empty.',
    'Every cited_sources entry must be non-empty.',
    'cited_sources must not contain duplicates.',
    'A satisfied verdict must leave missing_or_contradicting empty.',
    'not_met and unknown verdicts must explain what is missing, contradicting, or uncertain.',
    'Choose distinct compatible controls for a counter beat.',
    'Choose distinct compatible controls for a fallback chord.',
    'Choose distinct compatible controls for a chord.',
    'earliest_ms must be at least latest_ms.',
    'First counter beat must start at at_ms=0.',
    'A positive finding must cite at least one frame.',
    'Evidence frame IDs must be distinct.',
    'Use distinct meter observations.',
    'Choose a nonempty interval of lead times.',
    'Fallback companion or hold_ms requires fallback_binding.',
    'No observed binding at that index.',
    'Unknown companion binding.',
    'Unknown fallback binding.',
    'Unknown fallback companion binding.',
    'A framed interaction requires observed single-key press bindings.',
    'Choose at least one framed interaction binding.',
})

_OUTCOMES = frozenset({'defeat', 'voluntary_release', 'checkpoint', 'advancing', 'obstructed', 'uncertain'})
_TERMINAL_STATES = frozenset({
    'visible_defeat', 'voluntary_release', 'ongoing_or_cutoff', 'ambiguous', 'checkpoint_or_progress', 'obstructed',
})
_TERMINAL_SOURCES = frozenset({'displayed_frame', 'actor_claim_only', 'telemetry_only', 'none'})
_OUTCOME_ALLOWED_STATES: dict[str, list[str]] = {
    'defeat': ['visible_defeat'],
    'voluntary_release': ['voluntary_release'],
    'checkpoint': ['checkpoint_or_progress', 'voluntary_release'],
    'advancing': ['checkpoint_or_progress', 'ongoing_or_cutoff', 'voluntary_release'],
    'obstructed': ['obstructed', 'ongoing_or_cutoff', 'voluntary_release'],
    'uncertain': ['ambiguous', 'ongoing_or_cutoff', 'voluntary_release'],
}

_ENCOUNTER_ORDER_RE = re.compile(
    r'^A sequence requires distinct, ordered evidence frames '
    r'\(got first=(\d+), last=(\d+); MUST satisfy first < last '
    r'using two DIFFERENT displayed_frame_ids, or omit single-frame events from encounters\)\.$'
)
_TE_FRAME_NULL_RE = re.compile(
    r'^terminal_evidence\.frame must be null when source="([a-z_]+)" '
    r'\(only source="displayed_frame" may cite a displayed frame\)\.$'
)
_TE_VISIBLE_DEFEAT_RE = re.compile(
    r'^terminal_evidence\.state="visible_defeat" requires outcome="defeat", got "([a-z_]+)"\.$'
)
_TE_ACTOR_CLAIM_RE = re.compile(
    r'^terminal_evidence\.source="actor_claim_only" cannot certify outcome="([a-z_]+)"; '
    r'Actor claims alone never substitute for visual review evidence\. Use outcome="uncertain"\.$'
)
_TE_AMBIGUOUS_RE = re.compile(
    r'^terminal_evidence\.state="ambiguous" requires outcome="uncertain", got "([a-z_]+)"\.$'
)
_TE_REQUIRES_DISPLAYED_RE = re.compile(
    r'^outcome="([a-z_]+)" requires terminal_evidence\.source="displayed_frame" citing a displayed frame\.$'
)
_TE_INCONSISTENT_RE = re.compile(
    r'^Inconsistent outcome="([a-z_]+)" with terminal_evidence\.state="([a-z_]+)"\.'
)


def classify_tool_response_error(name: str, exc: Exception) -> str:
    """Map a tool-response failure to a closed-set trusted diagnostic without echoing untrusted text."""
    msg = str(exc or '')
    if msg.startswith((
        f'Expected function {name} in ChatCompletions response, got ',
        f'Expected {name} tool call, got ',
    )):
        return f'Previous response called an unexpected tool instead of "{name}"'
    if msg.startswith((f'Expected non-empty {name} ',)):
        return f'Previous "{name}" tool call returned empty arguments'
    if msg.startswith((
        f'Expected exactly one {name} ',
        f'ChatCompletions {name} response missing choices.',
        'Expected a Responses output item list.',
    )):
        return f'Previous response did not return exactly one "{name}" function call'
    if msg.startswith((
        f'Responses {name} request did not complete (response.incomplete)',
        f'Expected a completed {name} function call.',
        'Expected a completed Responses object.',
    )):
        return f'Previous "{name}" tool call was incomplete or truncated'
    return f'Previous response did not produce a valid completed "{name}" tool call'


def match_known_validator_message(body: str) -> str | None:
    """Return a trusted re-synthesized diagnostic only for explicitly known built-in validators."""
    if body in _KNOWN_STATIC_VALIDATOR_MESSAGES:
        return body
    m = _ENCOUNTER_ORDER_RE.match(body)
    if m:
        return (
            f'A sequence requires distinct, ordered evidence frames '
            f'(got first={int(m.group(1))}, last={int(m.group(2))}; MUST satisfy first < last '
            'using two DIFFERENT displayed_frame_ids, or omit single-frame events from encounters).'
        )
    m = _TE_FRAME_NULL_RE.match(body)
    if m and m.group(1) in _TERMINAL_SOURCES:
        return (
            f'terminal_evidence.frame must be null when source="{m.group(1)}" '
            '(only source="displayed_frame" may cite a displayed frame).'
        )
    m = _TE_VISIBLE_DEFEAT_RE.match(body)
    if m and m.group(1) in _OUTCOMES:
        return f'terminal_evidence.state="visible_defeat" requires outcome="defeat", got "{m.group(1)}".'
    m = _TE_ACTOR_CLAIM_RE.match(body)
    if m and m.group(1) in _OUTCOMES:
        return (
            f'terminal_evidence.source="actor_claim_only" cannot certify outcome="{m.group(1)}"; '
            'Actor claims alone never substitute for visual review evidence. Use outcome="uncertain".'
        )
    m = _TE_AMBIGUOUS_RE.match(body)
    if m and m.group(1) in _OUTCOMES:
        return f'terminal_evidence.state="ambiguous" requires outcome="uncertain", got "{m.group(1)}".'
    m = _TE_REQUIRES_DISPLAYED_RE.match(body)
    if m and m.group(1) in _OUTCOMES:
        return f'outcome="{m.group(1)}" requires terminal_evidence.source="displayed_frame" citing a displayed frame.'
    m = _TE_INCONSISTENT_RE.match(body)
    if m and m.group(1) in _OUTCOMES and m.group(2) in _TERMINAL_STATES:
        allowed = _OUTCOME_ALLOWED_STATES.get(m.group(1), [])
        return (
            f'Inconsistent outcome="{m.group(1)}" with terminal_evidence.state="{m.group(2)}". '
            f'Allowed terminal_evidence.state values for "{m.group(1)}": {allowed}.'
        )
    return None


def _format_enum_expected(values: list[Any], *, max_items: int = 10) -> str:
    shown = [repr(v) for v in values[:max_items]]
    if len(values) > max_items:
        return f'one of [{", ".join(shown)}, +{len(values) - max_items} more]'
    if len(shown) == 1:
        return shown[0]
    return f'{", ".join(shown[:-1])} or {shown[-1]}'


def format_pydantic_error(
    err: dict[str, Any],
    *,
    parameters: dict[str, Any],
    trusted_loc: tuple[str | int, ...],
    is_known_path: bool,
) -> tuple[str, bool, bool]:
    """Build a trusted, bounded Pydantic error message without echoing raw validator text.

    Returns `(message, is_encounter_order_error, is_design_order_error)`.
    """
    err_type = str(err.get('type') or '')
    ctx = err.get('ctx') if isinstance(err.get('ctx'), dict) else {}

    if err_type == 'string_too_long':
        max_len = ctx.get('max_length')
        got_len = len(err['input']) if isinstance(err.get('input'), str) else None
        base = (
            f'String should have at most {max_len} characters'
            if isinstance(max_len, int) else 'String exceeds maximum length'
        )
        if got_len is not None and isinstance(max_len, int) and got_len > max_len:
            return f'{base} (got {got_len} chars; shorten by at least {got_len - max_len} chars)', False, False
        if got_len is not None:
            return f'{base} (got {got_len} chars)', False, False
        return base, False, False

    if err_type == 'string_too_short':
        min_len = ctx.get('min_length')
        got_len = len(err['input']) if isinstance(err.get('input'), str) else None
        noun = 'character' if min_len == 1 else 'characters'
        base = (
            f'String should have at least {min_len} {noun}'
            if isinstance(min_len, int) else 'String is shorter than minimum length'
        )
        return (f'{base} (got {got_len} chars)' if got_len is not None else base), False, False

    if err_type in {'literal_error', 'enum'}:
        schema_vals = allowed_enum_values(parameters, trusted_loc) if is_known_path else []
        if schema_vals:
            return f'Input should be {_format_enum_expected(schema_vals)}', False, False
        return 'Input does not match any allowed value', False, False

    if err_type in {'greater_than_equal', 'greater_than', 'less_than_equal', 'less_than', 'multiple_of'}:
        bound_specs = {
            'greater_than_equal': ('ge', 'greater than or equal to'),
            'greater_than': ('gt', 'greater than'),
            'less_than_equal': ('le', 'less than or equal to'),
            'less_than': ('lt', 'less than'),
            'multiple_of': ('multiple_of', 'a multiple of'),
        }
        key, phrase = bound_specs[err_type]
        bound = ctx.get(key)
        if isinstance(bound, (int, float)) and not isinstance(bound, bool):
            return f'Input should be {phrase} {bound}', False, False
        return 'Input is outside the allowed numeric range', False, False

    if err_type in {'too_long', 'too_short'}:
        key = 'max_length' if err_type == 'too_long' else 'min_length'
        phrase = 'at most' if err_type == 'too_long' else 'at least'
        bound = ctx.get(key)
        actual = ctx.get('actual_length')
        if isinstance(bound, int):
            noun = 'item' if bound == 1 else 'items'
            extra = f' (got {actual})' if isinstance(actual, int) else ''
            return f'List should have {phrase} {bound} {noun}{extra}', False, False
        return 'List length is outside allowed bounds', False, False

    if err_type in _STATIC_TYPE_MESSAGES:
        return _STATIC_TYPE_MESSAGES[err_type], False, False

    if err_type == 'value_error':
        raw = str(err.get('msg') or '').strip()
        body = raw[len('Value error,'):].strip() if raw.startswith('Value error,') else raw
        matched = match_known_validator_message(body)
        if matched is not None:
            props = parameters.get('properties')
            has_enc = isinstance(props, dict) and 'encounters' in props
            has_des = isinstance(props, dict) and 'designs' in props
            is_enc_order = (
                has_enc and is_known_path and len(trusted_loc) == 2
                and trusted_loc[0] == 'encounters' and isinstance(trusted_loc[1], int)
                and bool(_ENCOUNTER_ORDER_RE.match(body))
            )
            is_des_order = (
                has_des and is_known_path and len(trusted_loc) == 2
                and trusted_loc[0] == 'designs' and isinstance(trusted_loc[1], int)
                and body == 'The prediction must precede contact.'
            )
            return f'Value error, {matched}', is_enc_order, is_des_order
        return 'Value failed schema validation constraint', False, False

    return 'Input failed schema validation', False, False
