"""Cross-generation attribution classification using validated PolicyTiming alongside physical edges."""
from __future__ import annotations

from typing import Any

from .decision_timing_validation import (
    AttributedTiming,
    is_int,
    is_non_neg_int,
    validate_physical_press_fields,
    validate_policy_timing,
)

__all__ = [
    'AttributedTiming',
    'chunk_skip_before_capture',
    'classify_post_activation_with_timing',
    'classify_same_ms_activation',
    'non_own_edge_details',
    'validate_physical_press_fields',
    'validate_policy_timing',
]


def _non_own_edge_source(info: AttributedTiming) -> str:
    if info.pointer_proven_at_first_edge:
        return 'pointer'
    if not info.pointer_known:
        return 'pointer_unknown_or_prior_reflex' if info.has_prior_reflex else 'pointer_unknown'
    if info.has_pointer and info.has_prior_reflex:
        return 'pointer_or_prior_reflex'
    if info.has_pointer:
        return 'pointer'
    return 'prior_reflex'


def non_own_edge_details(info: AttributedTiming, *, first_edge_ms: int | None) -> dict[str, Any]:
    """Return cross-generation / non-own first-edge metadata without bloating ordinary own-first entries."""
    if first_edge_ms is None or first_edge_ms == info.own_press_ms:
        return {}
    return {
        'first_edge_source': _non_own_edge_source(info),
        'policy_first_press_ms': info.own_press_ms,
    }


def chunk_skip_before_capture(
    info: AttributedTiming,
    *,
    activated_ms: int,
    capture_ms: int,
    cur_frame: Any,
    nxt_frame: Any,
    cur_policy: Any,
) -> str | None:
    """Return 'skipped_state_changed' only when confirmed strictly before capture on the same clock.

    Allows prior-generation confirmed state changes (skipped_policy <= cur_policy) to skip the
    current policy once activated, while rejecting missing confirmation, future skips, and same-ms
    ambiguous boundaries.
    """
    if info.chunk_outcome != 'skipped_state_changed':
        return None
    if activated_ms >= capture_ms:
        return None
    if info.skipped_confirmed_ms is None or info.skipped_confirmed_ms >= capture_ms:
        return None
    if info.skipped_received_ms is not None and info.skipped_received_ms >= capture_ms:
        return None
    if info.skipped_frame is not None:
        if is_non_neg_int(nxt_frame) and info.skipped_frame >= nxt_frame:
            return None
        if is_non_neg_int(cur_frame) and info.skipped_frame <= cur_frame:
            return None
    if info.skipped_policy is not None and is_int(cur_policy) and info.skipped_policy > cur_policy:
        return None
    return 'skipped_state_changed'


def classify_same_ms_activation(
    info: AttributedTiming,
    *,
    capture_ms: int,
    has_first_edge: bool,
    first_edge_ms: int | None,
) -> tuple[bool | None, dict[str, Any]]:
    """Refine same-ms activation boundary when validated PolicyTiming is present."""
    if not has_first_edge:
        return None, {}
    if first_edge_ms is None:
        return False, {}
    if first_edge_ms > capture_ms:
        return False, non_own_edge_details(info, first_edge_ms=first_edge_ms)
    # first_edge_ms == capture_ms == activated_ms
    details = non_own_edge_details(info, first_edge_ms=first_edge_ms)
    if not details:
        return None, {}
    if details['first_edge_source'] == 'prior_reflex':
        return False, {'physical_edge_before_capture': None, **details}
    return None, {'physical_edge_before_capture': None, 'own_press_before_capture': False, **details}


def classify_post_activation_with_timing(
    info: AttributedTiming,
    *,
    activated_ms: int,
    capture_ms: int,
    first_edge_ms: int | None,
    cur_frame: Any,
    nxt_frame: Any,
    cur_policy: Any,
) -> tuple[str, bool | None, dict[str, Any]]:
    """Classify activated_ms < capture_ms with validated PolicyTiming without collapsing prior reflex."""
    skip = chunk_skip_before_capture(
        info,
        activated_ms=activated_ms,
        capture_ms=capture_ms,
        cur_frame=cur_frame,
        nxt_frame=nxt_frame,
        cur_policy=cur_policy,
    )
    if first_edge_ms is None:
        return 'activated_no_new_input', False, ({'chunk_outcome': skip} if skip else {})

    details = non_own_edge_details(info, first_edge_ms=first_edge_ms)
    if first_edge_ms > capture_ms:
        extra = dict(details)
        if skip is not None:
            extra['chunk_outcome'] = skip
        return 'activated_before_new_input_after', False, extra

    own = info.own_press_ms
    if first_edge_ms == capture_ms:
        if not details:
            return 'same_ms_uncertain', None, {}
        extra = {'physical_edge_before_capture': None, **details}
        if details['first_edge_source'] == 'prior_reflex':
            if skip is not None:
                extra['chunk_outcome'] = skip
            return 'same_ms_uncertain', False, extra
        extra['own_press_before_capture'] = False
        return 'same_ms_uncertain', None, extra

    # first_edge_ms < capture_ms: physical edge strictly preceded capture.
    if own is not None and own < capture_ms:
        return 'first_input_before_capture', True, details

    source = details['first_edge_source']
    if own is not None and own == capture_ms:
        if source == 'pointer':
            return 'first_input_before_capture', True, {'own_press_before_capture': None, **details}
        return 'same_ms_uncertain', None, {
            'physical_edge_before_capture': True,
            'own_press_before_capture': None,
            **details,
        }

    # own is None or own > capture_ms: current policy did NOT press any key before capture.
    if source == 'prior_reflex':
        relation = (
            'prior_reflex_before_capture_no_own_input'
            if own is None else 'prior_reflex_before_capture_own_press_after'
        )
        extra = {'physical_edge_before_capture': True, **details}
        if skip is not None:
            extra['chunk_outcome'] = skip
        return relation, False, extra

    if source == 'pointer':
        extra = {'own_press_before_capture': False, **details}
        if skip is not None:
            extra['chunk_outcome'] = skip
        return 'first_input_before_capture', True, extra

    extra = {'physical_edge_before_capture': True, 'own_press_before_capture': False, **details}
    if skip is not None:
        extra['chunk_outcome'] = skip
    return 'first_edge_attribution_uncertain', None, extra
