"""Grounding and evidence error formatting for independent goal verification.

Synthesizes bounded, actionable diagnostics strictly from known fields, source
indices, validated source_id tokens, and allowlisted evidence error patterns.
"""
from __future__ import annotations

from collections.abc import Iterable, Sequence
import re
from typing import Any

from .goal_schema_errors import MAX_VERIFICATION_ERROR_CHARS, match_contract_validator_message

_MAX_REPORTED_SOURCES = 6
_STRICT_SOURCE_ID_RE = re.compile(r'^(?:final_observation|episode_frame:\d{1,10})$')
_SAFE_SOURCE_ID_RE = re.compile(r'^[A-Za-z][A-Za-z0-9_.:-]{0,63}$')
_SECRET_LIKE_RE = re.compile(r'(?:^|[^A-Za-z0-9])(?:sk-|gh[pousr]_|AIza|Bearer\b)', re.IGNORECASE)
_CITED_INDEX_RE = re.compile(r'cited_sources\[(\d+)\]')
_MORE_COUNT_RE = re.compile(r'\(\+(\d+) more\)$')
_SAFE_BUILTIN_TYPES = frozenset({
    'NoneType', 'bool', 'int', 'float', 'str', 'bytes', 'bytearray', 'list', 'tuple', 'dict', 'set',
})

_UNKNOWN_CITED_RE = re.compile(
    r'^Goal verification cited unknown source_id\(s\): '
    r'(cited_sources\[\d+\](?:, cited_sources\[\d+\]){0,5}(?: \(\+\d+ more\))?)\. '
    r'Allowed source_ids=\[([^\n]*)\]\.'
    r"( A satisfied verdict must cite the unique post-release final evidence source "
    r"'([A-Za-z][A-Za-z0-9_.:-]{0,63})' in cited_sources; "
    r"historical context frames alone cannot certify completion\.)?$"
)
_STALE_SATISFIED_RE = re.compile(
    r"^A satisfied verdict must cite the unique post-release final evidence source "
    r"'([A-Za-z][A-Za-z0-9_.:-]{0,63})' in cited_sources; "
    r"historical context frames alone cannot certify completion\.$"
)

_EVIDENCE_CONTAINER_RE = re.compile(
    r'^(final_observation(?:\.screenshots(?:\[0\])?)?) must be a (dict|list), got ([A-Za-z_][A-Za-z0-9_]{0,32})\.$'
)
_EVIDENCE_HEADER_RE = re.compile(
    r'^(final_observation|episode_frame:\d{1,10}): payload does not start with a valid (JPEG|PNG|WEBP) header\.$'
)
_EVIDENCE_SIMPLE_RE = re.compile(
    r'^(final_observation|episode_frame:\d{1,10}): '
    r'(image bytes are empty or invalid\.|bytes failed raster image decode\.|base64_image is empty\.)$'
)
_EVIDENCE_B64_TYPE_RE = re.compile(
    r'^(final_observation|episode_frame:\d{1,10}): base64_image must be a string, got ([A-Za-z_][A-Za-z0-9_]{0,32})\.$'
)
_EVIDENCE_B64_INVALID_RE = re.compile(
    r'^(final_observation|episode_frame:\d{1,10}): invalid base64 encoding\b'
)
_EVIDENCE_AT_MS_RE = re.compile(
    r'^post_release_refresh screenshot with timebase="(run_elapsed_ms|session_ms)" '
    r'requires non-negative integer at_ms\.$'
)
_EVIDENCE_STALE_RE = re.compile(
    r'^Stale final_observation: (frame_seq|session_ms)=(\d{1,12}) '
    r'precedes latest episode (frame_seq|session_ms)=(\d{1,12})\.$'
)


def is_safe_source_id(value: Any, *, strict: bool = False) -> bool:
    if type(value) is not str:
        return False
    if strict:
        return bool(_STRICT_SOURCE_ID_RE.fullmatch(value))
    return (
        bool(_SAFE_SOURCE_ID_RE.fullmatch(value))
        and '..' not in value
        and not _SECRET_LIKE_RE.search(value)
    )


def _bounded_allowed_sources(
    allowed_sources: Iterable[str],
    *,
    final_source_id: str | None = None,
    strict: bool = False,
) -> tuple[list[str], int]:
    cleaned = sorted({src for src in allowed_sources if is_safe_source_id(src, strict=strict)})
    if len(cleaned) <= _MAX_REPORTED_SOURCES:
        return cleaned, 0
    chosen: list[str] = []
    if final_source_id and final_source_id in cleaned:
        chosen.append(final_source_id)
    for src in cleaned:
        if len(chosen) >= _MAX_REPORTED_SOURCES:
            break
        if src not in chosen:
            chosen.append(src)
    chosen.sort()
    return chosen, len(cleaned) - len(chosen)


def build_cited_sources_grounding_message(
    *,
    invalid_indices: Sequence[int],
    allowed_sources: Iterable[str],
    final_source_id: str,
    missing_final_for_satisfied: bool,
) -> str:
    """Build an actionable, bounded ValueError message for GoalAssessment.check without raw values."""
    final_label = final_source_id if is_safe_source_id(final_source_id) else 'final_observation'
    safe_indices = [idx for idx in invalid_indices if type(idx) is int and idx >= 0]
    if safe_indices:
        shown_idx = [f'cited_sources[{idx}]' for idx in safe_indices[:_MAX_REPORTED_SOURCES]]
        idx_more = len(safe_indices) - len(shown_idx)
        idx_text = ', '.join(shown_idx) + (f' (+{idx_more} more)' if idx_more > 0 else '')
        shown_allowed, allowed_more = _bounded_allowed_sources(
            allowed_sources, final_source_id=final_label,
        )
        allowed_items = [repr(src) for src in shown_allowed]
        if allowed_more > 0:
            allowed_items.append(f'+{allowed_more} more')
        msg = (
            f'Goal verification cited unknown source_id(s): {idx_text}. '
            f'Allowed source_ids=[{", ".join(allowed_items)}].'
        )
        if missing_final_for_satisfied:
            msg += (
                f' A satisfied verdict must cite the unique post-release final evidence source '
                f'{final_label!r} in cited_sources; historical context frames alone cannot certify completion.'
            )
        return msg
    return (
        f'A satisfied verdict must cite the unique post-release final evidence source '
        f'{final_label!r} in cited_sources; historical context frames alone cannot certify completion.'
    )


def format_evidence_error(
    raw: Any,
    *,
    fallback: str = 'Final visible evidence failed validation.',
) -> str:
    """Preserve known goal_evidence diagnostics strictly from allowlisted patterns."""
    if type(raw) is not str:
        return fallback
    text = raw.strip()
    if not text:
        return fallback
    match = _EVIDENCE_CONTAINER_RE.fullmatch(text)
    if match:
        target, expected, got = match.groups()
        safe_got = got if got in _SAFE_BUILTIN_TYPES else 'invalid_type'
        return f'{target} must be a {expected}, got {safe_got}.'
    match = _EVIDENCE_HEADER_RE.fullmatch(text)
    if match:
        label, kind = match.groups()
        return f'{label}: payload does not start with a valid {kind} header.'
    match = _EVIDENCE_SIMPLE_RE.fullmatch(text)
    if match:
        label, reason = match.groups()
        return f'{label}: {reason}'
    match = _EVIDENCE_B64_TYPE_RE.fullmatch(text)
    if match:
        label, got = match.groups()
        safe_got = got if got in _SAFE_BUILTIN_TYPES else 'invalid_type'
        return f'{label}: base64_image must be a string, got {safe_got}.'
    match = _EVIDENCE_B64_INVALID_RE.match(text)
    if match:
        return f'{match.group(1)}: invalid base64 encoding.'
    match = _EVIDENCE_AT_MS_RE.fullmatch(text)
    if match:
        return f'post_release_refresh screenshot with timebase="{match.group(1)}" requires non-negative integer at_ms.'
    match = _EVIDENCE_STALE_RE.fullmatch(text)
    if match:
        left_k, left_v, right_k, right_v = match.groups()
        if left_k == right_k:
            return f'Stale final_observation: {left_k}={left_v} precedes latest episode {right_k}={right_v}.'
    return fallback


def _compact_cited_locs(locs: str) -> str:
    indices = _CITED_INDEX_RE.findall(locs)
    if not indices:
        return 'cited_sources'
    more_match = _MORE_COUNT_RE.search(locs)
    more_suffix = f' (+{more_match.group(1)} more)' if more_match else ''
    if len(indices) == 1:
        return f'cited_sources[{indices[0]}]{more_suffix}'
    return f'cited_sources[{",".join(indices)}]{more_suffix}'


def _fit_allowed_suffix(
    base: str,
    shown: list[str],
    omitted: int,
    *,
    final_label: str | None = None,
    max_chars: int = MAX_VERIFICATION_ERROR_CHARS,
) -> str:
    if not shown:
        return base
    ordered = list(shown)
    if final_label and final_label in ordered:
        ordered = [final_label, *[item for item in ordered if item != final_label]]
    total = len(ordered) + max(0, omitted)
    picked: list[str] = []
    for item in ordered:
        candidate_list = sorted([*picked, item])
        rem = total - len(candidate_list)
        more = f', +{rem} more' if rem > 0 else ''
        candidate = f'{base} (allowed: {", ".join(candidate_list)}{more})'
        if len(candidate) <= max_chars:
            picked.append(item)
        else:
            break
    if not picked:
        return base
    final_list = sorted(picked)
    rem = total - len(final_list)
    more = f', +{rem} more' if rem > 0 else ''
    return f'{base} (allowed: {", ".join(final_list)}{more})'


def format_grounding_value_error(
    exc: ValueError,
    *,
    allowed_sources: Sequence[str] | None = None,
    final_source_id: str | None = None,
) -> str | None:
    """Format known GoalAssessment grounding or contract ValueError without raw untrusted text."""
    try:
        raw_msg = str(exc)
    except Exception:
        return None
    if type(raw_msg) is not str:
        return None
    msg = raw_msg.strip()
    match = _UNKNOWN_CITED_RE.fullmatch(msg)
    if match:
        locs, raw_allowed, satisfied_clause, raw_final = match.groups()
        compact_locs = _compact_cited_locs(locs)
        final_label = (
            final_source_id
            if final_source_id and is_safe_source_id(final_source_id)
            else (raw_final if is_safe_source_id(raw_final, strict=True) else 'final_observation')
        )
        if allowed_sources is not None:
            shown, omitted = _bounded_allowed_sources(allowed_sources, final_source_id=final_label)
        else:
            raw_tokens = [tok.strip().strip("'\"") for tok in raw_allowed.split(',')]
            shown, omitted = _bounded_allowed_sources(raw_tokens, final_source_id=final_label, strict=True)
        base = f'{compact_locs}: unknown source_id'
        if satisfied_clause:
            base += f'; satisfied verdict must cite {final_label}'
        return _fit_allowed_suffix(base, shown, omitted, final_label=final_label)

    match = _STALE_SATISFIED_RE.fullmatch(msg)
    if match:
        raw_final = match.group(1)
        final_label = (
            final_source_id
            if final_source_id and is_safe_source_id(final_source_id)
            else (raw_final if is_safe_source_id(raw_final, strict=True) else 'final_observation')
        )
        return (
            f'cited_sources: satisfied verdict must cite {final_label}; '
            'historical frames alone cannot certify completion'
        )

    return match_contract_validator_message(msg)
