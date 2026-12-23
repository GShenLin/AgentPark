"""Same-clock chronological boundary between a selected decision and its adjacent next capture."""
from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from .decision_timing_attribution import (
    classify_post_activation_with_timing,
    classify_same_ms_activation,
    non_own_edge_details,
    validate_physical_press_fields,
    validate_policy_timing,
)

TIMING_BASIS = 'same_clock_adjacent_order_not_causality'

_SUBSEQUENT_OBSERVATION_KEYS = (
    'subsequent_effect',
    'subsequent_evidence',
    'subsequent_credited',
)


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_non_neg_int(value: Any) -> bool:
    return _is_int(value) and value >= 0


def index_selections(selections: Sequence[Any]) -> tuple[dict[int, dict[str, Any]], set[int]]:
    """Index selection records by unique integer decision ID."""
    by_decision: dict[int, dict[str, Any]] = {}
    duplicates: set[int] = set()
    for item in selections:
        if not isinstance(item, dict):
            continue
        decision = item.get('decision')
        if not _is_int(decision):
            continue
        if decision in by_decision:
            duplicates.add(decision)
        else:
            by_decision[decision] = item
    return by_decision, duplicates


def has_subsequent_observation(item: dict[str, Any]) -> bool:
    """Return True only when an immediate (decision -> decision+1) observation is present."""
    return any(item.get(key) is not None for key in _SUBSEQUENT_OBSERVATION_KEYS)


def _extract_next_capture_ms(nxt: dict[str, Any]) -> tuple[int | None, str | None]:
    """Read the adjacent next capture timestamp from same-clock episode fields."""
    candidates: list[int] = []
    sources = (
        (nxt.get('dispatch'), 'observed_ms'),
        (nxt.get('actor_actions_before'), 'frame_ms'),
        (nxt.get('player_actions_before'), 'frame_ms'),
    )
    for container, key in sources:
        if not isinstance(container, dict) or key not in container or container[key] is None:
            continue
        value = container[key]
        if not _is_non_neg_int(value):
            return None, 'invalid_next_capture_ms'
        candidates.append(value)
    if not candidates:
        return None, 'missing_next_capture_ms'
    if len(set(candidates)) > 1:
        return None, 'conflicting_next_capture_ms'
    return candidates[0], None


def _normalized_inherited(dispatch: dict[str, Any]) -> list[str] | None:
    if 'inherited' not in dispatch or dispatch['inherited'] is None:
        return None
    raw = dispatch['inherited']
    if not isinstance(raw, (list, tuple)):
        return None
    return sorted({control for control in raw if isinstance(control, str) and control})


def _insufficient(
    reason: str,
    *,
    active_before_capture: bool | None = None,
    new_input_before_capture: bool | None = None,
    **extra: Any,
) -> dict[str, Any]:
    out: dict[str, Any] = {
        'relation': 'insufficient_timing',
        'reason': reason,
        'active_before_capture': active_before_capture,
        'new_input_before_capture': new_input_before_capture,
    }
    out.update(extra)
    out['basis'] = TIMING_BASIS
    return out


def build_subsequent_timing(
    item: dict[str, Any],
    by_decision: dict[int, dict[str, Any]],
    duplicates: set[int],
) -> dict[str, Any] | None:
    """Build a compact chronological boundary for an immediate subsequent observation.

    Compares policy activation and first new input edge strictly against the immediately
    following decision's capture timestamp on the same episode millisecond clock. Never
    infers pre-capture execution from full-lifecycle control summaries, never pairs
    non-contiguous or delayed review frames, and never treats chronological precedence
    as causal proof.
    """
    if not isinstance(item, dict) or not has_subsequent_observation(item):
        return None

    decision = item.get('decision')
    if not _is_int(decision):
        return _insufficient('invalid_decision')
    if decision in duplicates:
        return _insufficient('duplicate_decision')

    next_decision = decision + 1
    policy = item.get('policy')
    dispatch = item.get('dispatch')
    if policy is None or not isinstance(dispatch, dict):
        reason = 'no_policy_dispatch' if policy is None else 'missing_dispatch'
        extra: dict[str, Any] = {}
        if next_decision not in duplicates and next_decision in by_decision:
            cap_ms, cap_err = _extract_next_capture_ms(by_decision[next_decision])
            if cap_err is None and cap_ms is not None:
                cur_frame, nxt_frame = item.get('frame'), by_decision[next_decision].get('frame')
                if not (_is_non_neg_int(cur_frame) and _is_non_neg_int(nxt_frame) and nxt_frame <= cur_frame):
                    extra['next_decision'] = next_decision
                    extra['next_frame_ms'] = cap_ms
        return _insufficient(reason, **extra)

    cur_observed_ms = dispatch.get('observed_ms')
    if cur_observed_ms is not None and not _is_non_neg_int(cur_observed_ms):
        return _insufficient('invalid_dispatch_timing')

    has_activated = 'activated_ms' in dispatch
    activated_ms = dispatch.get('activated_ms')
    if activated_ms is not None and not _is_non_neg_int(activated_ms):
        return _insufficient('invalid_dispatch_timing')

    has_first_edge = 'first_edge_ms' in item
    first_edge_ms = item.get('first_edge_ms')
    if first_edge_ms is not None and not _is_non_neg_int(first_edge_ms):
        return _insufficient('invalid_dispatch_timing')

    if (
        (cur_observed_ms is not None and activated_ms is not None and activated_ms < cur_observed_ms)
        or (activated_ms is not None and first_edge_ms is not None and first_edge_ms < activated_ms)
        or (activated_ms is None and first_edge_ms is not None)
        or (
            has_first_edge
            and first_edge_ms is None
            and bool(item.get('observed_controls') or dispatch.get('presses') or dispatch.get('pointer_events'))
        )
    ):
        return _insufficient('inconsistent_dispatch_timing')

    (
        has_disp_presses,
        disp_presses,
        has_disp_first_press,
        disp_first_press,
        pointer_known,
        has_pointer,
        phys_err,
    ) = validate_physical_press_fields(
        item,
        dispatch,
        activated_ms=activated_ms,
        has_first_edge=has_first_edge,
        first_edge_ms=first_edge_ms,
    )

    cur_frame = item.get('frame')
    attributed = None
    timing_conflict_reason: str | None = None
    if phys_err is None:
        attributed, timing_err, hard_conflict = validate_policy_timing(
            item,
            dispatch,
            cur_observed_ms=cur_observed_ms,
            cur_frame=cur_frame,
            activated_ms=activated_ms,
            has_first_edge=has_first_edge,
            first_edge_ms=first_edge_ms,
            has_disp_presses=has_disp_presses,
            disp_presses=disp_presses,
            has_disp_first_press=has_disp_first_press,
            disp_first_press=disp_first_press,
            pointer_known=pointer_known,
            has_pointer=has_pointer,
        )
        if timing_err is not None:
            if hard_conflict:
                return _insufficient(timing_err)
            timing_conflict_reason = timing_err

    timing_fields: dict[str, Any] = {}
    if has_activated:
        timing_fields['activated_ms'] = activated_ms
    if has_first_edge and phys_err is None:
        timing_fields['first_edge_ms'] = first_edge_ms

    if next_decision in duplicates:
        return _insufficient('duplicate_next_decision', **timing_fields)
    nxt = by_decision.get(next_decision)
    if nxt is None:
        return _insufficient('missing_next_decision', **timing_fields)

    capture_ms, cap_err = _extract_next_capture_ms(nxt)
    if cap_err is not None or capture_ms is None:
        return _insufficient(cap_err or 'missing_next_capture_ms', next_decision=next_decision, **timing_fields)

    if cur_observed_ms is not None and capture_ms <= cur_observed_ms:
        return _insufficient(
            'non_monotonic_capture',
            next_decision=next_decision,
            next_frame_ms=capture_ms,
            **timing_fields,
        )
    nxt_frame = nxt.get('frame')
    if _is_non_neg_int(cur_frame) and _is_non_neg_int(nxt_frame) and nxt_frame <= cur_frame:
        return _insufficient(
            'non_advancing_frame',
            next_decision=next_decision,
            next_frame_ms=capture_ms,
            **timing_fields,
        )

    if not has_activated:
        return _insufficient(
            'missing_dispatch_timing',
            next_decision=next_decision,
            next_frame_ms=capture_ms,
            **timing_fields,
        )

    if phys_err is not None:
        active_before = None if activated_ms is None else (
            True if activated_ms < capture_ms else (False if activated_ms > capture_ms else None)
        )
        extra_phys: dict[str, Any] = {
            'next_decision': next_decision,
            'next_frame_ms': capture_ms,
            'activated_ms': activated_ms,
        }
        if active_before is True:
            inherited = _normalized_inherited(dispatch)
            if inherited is not None:
                extra_phys['inherited_controls'] = inherited
        return _insufficient(
            phys_err,
            active_before_capture=active_before,
            new_input_before_capture=(False if active_before is False else None),
            **extra_phys,
        )

    if activated_ms is None:
        return {
            'relation': 'not_activated',
            'active_before_capture': False,
            'new_input_before_capture': False,
            'next_decision': next_decision,
            'next_frame_ms': capture_ms,
            'activated_ms': None,
            'first_edge_ms': None,
            'basis': TIMING_BASIS,
        }

    if activated_ms > capture_ms:
        out: dict[str, Any] = {
            'relation': 'activated_after_capture',
            'active_before_capture': False,
            'new_input_before_capture': False,
            'next_decision': next_decision,
            'next_frame_ms': capture_ms,
            'activated_ms': activated_ms,
        }
        if has_first_edge:
            out['first_edge_ms'] = first_edge_ms
            if attributed is not None:
                out.update(non_own_edge_details(attributed, first_edge_ms=first_edge_ms))
        if timing_conflict_reason is not None:
            out['reason'] = timing_conflict_reason
        out['basis'] = TIMING_BASIS
        return out

    if activated_ms == capture_ms:
        extra_same: dict[str, Any] = {}
        if attributed is not None:
            new_input_before, extra_same = classify_same_ms_activation(
                attributed,
                capture_ms=capture_ms,
                has_first_edge=has_first_edge,
                first_edge_ms=first_edge_ms,
            )
        elif not has_first_edge:
            new_input_before = None
        elif first_edge_ms is None or first_edge_ms > capture_ms:
            new_input_before = False
        else:
            new_input_before = None
        out = {
            'relation': 'same_ms_uncertain',
            'active_before_capture': None,
            'new_input_before_capture': new_input_before,
            'next_decision': next_decision,
            'next_frame_ms': capture_ms,
            'activated_ms': activated_ms,
        }
        if has_first_edge:
            out['first_edge_ms'] = first_edge_ms
        out.update(extra_same)
        if timing_conflict_reason is not None:
            out['reason'] = timing_conflict_reason
        out['basis'] = TIMING_BASIS
        return out

    # activated_ms < capture_ms: policy was active before the adjacent capture.
    inherited = _normalized_inherited(dispatch)
    if not has_first_edge:
        extra_missing: dict[str, Any] = {
            'next_decision': next_decision,
            'next_frame_ms': capture_ms,
            'activated_ms': activated_ms,
        }
        if inherited is not None:
            extra_missing['inherited_controls'] = inherited
        return _insufficient(
            'missing_first_edge_ms',
            active_before_capture=True,
            new_input_before_capture=None,
            **extra_missing,
        )

    extra_attr: dict[str, Any] = {}
    if timing_conflict_reason is not None:
        if first_edge_ms is None:
            relation, new_input_before = 'activated_no_new_input', False
        elif first_edge_ms > capture_ms:
            relation, new_input_before = 'activated_before_new_input_after', False
        elif first_edge_ms == capture_ms:
            relation, new_input_before = 'same_ms_uncertain', None
            extra_attr['physical_edge_before_capture'] = None
        else:
            relation, new_input_before = 'first_edge_attribution_uncertain', None
            extra_attr['physical_edge_before_capture'] = True
        extra_attr['reason'] = timing_conflict_reason
    elif attributed is not None:
        relation, new_input_before, extra_attr = classify_post_activation_with_timing(
            attributed,
            activated_ms=activated_ms,
            capture_ms=capture_ms,
            first_edge_ms=first_edge_ms,
            cur_frame=cur_frame,
            nxt_frame=nxt_frame,
            cur_policy=policy,
        )
    elif first_edge_ms is None:
        relation = 'activated_no_new_input'
        new_input_before = False
    elif first_edge_ms > capture_ms:
        relation = 'activated_before_new_input_after'
        new_input_before = False
    elif first_edge_ms == capture_ms:
        relation = 'same_ms_uncertain'
        new_input_before = None
    else:
        relation = 'first_input_before_capture'
        new_input_before = True

    out = {
        'relation': relation,
        'active_before_capture': True,
        'new_input_before_capture': new_input_before,
        'next_decision': next_decision,
        'next_frame_ms': capture_ms,
        'activated_ms': activated_ms,
        'first_edge_ms': first_edge_ms,
    }
    out.update(extra_attr)
    if inherited is not None:
        out['inherited_controls'] = inherited
    out['basis'] = TIMING_BASIS
    return out
