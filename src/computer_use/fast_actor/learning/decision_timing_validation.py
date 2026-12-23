"""Validation of physical DispatchReceipt press/pointer fields and optional PolicyTiming records."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

_OWN_PRESS_DEPENDENT_KEYS = (
    'first_press_control',
    'first_press_origin',
    'first_chunk_press_ms',
    'first_chunk_press_control',
    'activated_to_first_press_ms',
    'observed_to_first_press_ms',
    'activated_to_chunk_press_ms',
    'observed_to_chunk_press_ms',
)


def is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def is_non_neg_int(value: Any) -> bool:
    return is_int(value) and value >= 0


@dataclass(frozen=True)
class AttributedTiming:
    """Validated current-policy attribution facts extracted from dispatch['timing']."""

    own_press_ms: int | None
    has_prior_reflex: bool
    pointer_known: bool
    has_pointer: bool | None
    pointer_proven_at_first_edge: bool
    chunk_outcome: str | None
    skipped_frame: int | None
    skipped_policy: int | None
    skipped_confirmed_ms: int | None
    skipped_received_ms: int | None


def validate_physical_press_fields(
    item: dict[str, Any],
    dispatch: dict[str, Any],
    *,
    activated_ms: int | None,
    has_first_edge: bool,
    first_edge_ms: int | None,
) -> tuple[bool, dict[str, int], bool, dict[str, int], bool, bool | None, str | None]:
    """Validate DispatchReceipt's own physical press/pointer fields before optional PolicyTiming checks."""
    if 'pointer_events' not in dispatch or dispatch['pointer_events'] is None:
        pointer_known = False
        has_pointer: bool | None = None
    else:
        raw_pointer = dispatch['pointer_events']
        if not is_non_neg_int(raw_pointer):
            return False, {}, False, {}, False, None, 'inconsistent_dispatch_timing'
        pointer_known = True
        has_pointer = raw_pointer > 0
        observed_controls = item.get('observed_controls')
        if not has_pointer and isinstance(observed_controls, (list, tuple)) and 'move_relative' in observed_controls:
            return False, {}, False, {}, False, None, 'inconsistent_dispatch_timing'

    has_disp_presses = 'presses' in dispatch and dispatch['presses'] is not None
    disp_presses: dict[str, int] = {}
    if has_disp_presses:
        raw_presses = dispatch['presses']
        if not isinstance(raw_presses, dict):
            return False, {}, False, {}, False, None, 'inconsistent_dispatch_timing'
        for key, count in raw_presses.items():
            if not isinstance(key, str) or not key or not is_int(count) or count <= 0:
                return False, {}, False, {}, False, None, 'inconsistent_dispatch_timing'
            disp_presses[key] = count

    has_disp_first_press = 'first_press_ms' in dispatch and dispatch['first_press_ms'] is not None
    disp_first_press: dict[str, int] = {}
    if has_disp_first_press:
        raw_fp = dispatch['first_press_ms']
        if not isinstance(raw_fp, dict):
            return False, {}, False, {}, False, None, 'inconsistent_dispatch_timing'
        for key, ts in raw_fp.items():
            if not isinstance(key, str) or not key or not is_non_neg_int(ts):
                return False, {}, False, {}, False, None, 'inconsistent_dispatch_timing'
            if activated_ms is not None and ts < activated_ms:
                return False, {}, False, {}, False, None, 'inconsistent_dispatch_timing'
            disp_first_press[key] = ts

    if has_disp_presses and has_disp_first_press and set(disp_presses) != set(disp_first_press):
        return False, {}, False, {}, False, None, 'inconsistent_dispatch_timing'

    if has_first_edge:
        if first_edge_ms is None:
            if disp_presses or disp_first_press or has_pointer:
                return False, {}, False, {}, False, None, 'inconsistent_dispatch_timing'
        else:
            if pointer_known and not has_pointer:
                if (has_disp_presses and not disp_presses) or (has_disp_first_press and not disp_first_press):
                    return False, {}, False, {}, False, None, 'inconsistent_dispatch_timing'
            if disp_first_press:
                earliest_press = min(disp_first_press.values())
                if earliest_press < first_edge_ms:
                    return False, {}, False, {}, False, None, 'inconsistent_dispatch_timing'
                if pointer_known and not has_pointer and earliest_press != first_edge_ms:
                    return False, {}, False, {}, False, None, 'inconsistent_dispatch_timing'

    return has_disp_presses, disp_presses, has_disp_first_press, disp_first_press, pointer_known, has_pointer, None


def _validate_own_press_fields(
    timing: dict[str, Any],
    *,
    activated_ms: int,
    timing_observed: int | None,
    has_first_edge: bool,
    first_edge_ms: int | None,
) -> tuple[int | None, dict[str, int], bool, bool]:
    """Validate internal consistency of PolicyTiming's own-press fields."""
    own_press_ms = timing.get('first_press_ms')
    raw_by_ctrl = timing.get('first_press_by_control')
    if own_press_ms is None:
        if raw_by_ctrl is not None and (not isinstance(raw_by_ctrl, dict) or bool(raw_by_ctrl)):
            return None, {}, False, False
        if timing.get('chunk_outcome') == 'started':
            return None, {}, False, False
        if any(timing.get(k) is not None for k in _OWN_PRESS_DEPENDENT_KEYS):
            return None, {}, False, False
        return None, {}, False, True

    if not is_non_neg_int(own_press_ms) or own_press_ms < activated_ms:
        return None, {}, False, False
    if has_first_edge and (first_edge_ms is None or first_edge_ms > own_press_ms):
        return None, {}, False, False

    ctrl = timing.get('first_press_control')
    if ctrl is not None and (not isinstance(ctrl, str) or not ctrl):
        return None, {}, False, False

    own_by_control: dict[str, int] = {}
    has_full_by_control = False
    if raw_by_ctrl is not None:
        if not isinstance(raw_by_ctrl, dict) or not raw_by_ctrl:
            return None, {}, False, False
        for key, ts in raw_by_ctrl.items():
            if not isinstance(key, str) or not key or not is_non_neg_int(ts) or ts < activated_ms:
                return None, {}, False, False
            own_by_control[key] = ts
        if min(own_by_control.values()) != own_press_ms:
            return None, {}, False, False
        if ctrl is not None and own_by_control.get(ctrl) != own_press_ms:
            return None, {}, False, False
        has_full_by_control = True
    elif ctrl is not None:
        own_by_control[ctrl] = own_press_ms

    delta_act = timing.get('activated_to_first_press_ms')
    if delta_act is not None and (not is_non_neg_int(delta_act) or delta_act != own_press_ms - activated_ms):
        return None, {}, False, False
    delta_obs = timing.get('observed_to_first_press_ms')
    if delta_obs is not None and timing_observed is not None:
        if not is_non_neg_int(delta_obs) or delta_obs != own_press_ms - timing_observed:
            return None, {}, False, False

    chunk_ms = timing.get('first_chunk_press_ms')
    if chunk_ms is not None:
        if not is_non_neg_int(chunk_ms) or chunk_ms < own_press_ms:
            return None, {}, False, False
        chunk_ctrl = timing.get('first_chunk_press_control')
        if chunk_ctrl is not None:
            if not isinstance(chunk_ctrl, str) or not chunk_ctrl:
                return None, {}, False, False
            if has_full_by_control and (chunk_ctrl not in own_by_control or own_by_control[chunk_ctrl] > chunk_ms):
                return None, {}, False, False
        d_c_act = timing.get('activated_to_chunk_press_ms')
        if d_c_act is not None and (not is_non_neg_int(d_c_act) or d_c_act != chunk_ms - activated_ms):
            return None, {}, False, False
        d_c_obs = timing.get('observed_to_chunk_press_ms')
        if d_c_obs is not None and timing_observed is not None:
            if not is_non_neg_int(d_c_obs) or d_c_obs != chunk_ms - timing_observed:
                return None, {}, False, False

    return own_press_ms, own_by_control, has_full_by_control, True


def _validate_skipped_chunk(
    timing: dict[str, Any],
) -> tuple[str | None, int | None, int | None, int | None, int | None, bool]:
    chunk_outcome = timing.get('chunk_outcome')
    if chunk_outcome is not None and not isinstance(chunk_outcome, str):
        return None, None, None, None, None, False
    skipped_chunk = timing.get('skipped_chunk')
    if skipped_chunk is None:
        return chunk_outcome, None, None, None, None, True
    if not isinstance(skipped_chunk, dict):
        return None, None, None, None, None, False

    skipped_frame = skipped_chunk.get('frame')
    if skipped_frame is not None and not is_non_neg_int(skipped_frame):
        return None, None, None, None, None, False
    skipped_policy = skipped_chunk.get('policy')
    if skipped_policy is not None and not is_int(skipped_policy):
        return None, None, None, None, None, False
    skipped_confirmed_ms = skipped_chunk.get('confirmed_ms')
    if skipped_confirmed_ms is not None and not is_non_neg_int(skipped_confirmed_ms):
        return None, None, None, None, None, False
    skipped_received_ms = skipped_chunk.get('received_ms')
    if skipped_received_ms is not None and not is_non_neg_int(skipped_received_ms):
        return None, None, None, None, None, False
    raw_onset = skipped_chunk.get('onset_ms')
    if raw_onset is not None:
        if not is_non_neg_int(raw_onset):
            return None, None, None, None, None, False
        if skipped_confirmed_ms is not None and raw_onset > skipped_confirmed_ms:
            return None, None, None, None, None, False
    return chunk_outcome, skipped_frame, skipped_policy, skipped_confirmed_ms, skipped_received_ms, True


def validate_policy_timing(
    item: dict[str, Any],
    dispatch: dict[str, Any],
    *,
    cur_observed_ms: int | None,
    cur_frame: Any,
    activated_ms: int | None,
    has_first_edge: bool,
    first_edge_ms: int | None,
    has_disp_presses: bool,
    disp_presses: dict[str, int],
    has_disp_first_press: bool,
    disp_first_press: dict[str, int],
    pointer_known: bool,
    has_pointer: bool | None,
) -> tuple[AttributedTiming | None, str | None, bool]:
    """Validate optional dispatch['timing'] against policy identity, clock, and physical edges.

    Returns (attributed, error_reason, hard_identity_conflict).
    """
    if 'timing' not in dispatch or dispatch['timing'] is None:
        return None, None, False
    timing = dispatch['timing']
    if not isinstance(timing, dict) or activated_ms is None:
        return None, 'conflicting_policy_timing', True

    policy = item.get('policy')
    timing_policy = timing.get('policy')
    if not is_int(timing_policy) or timing_policy != policy:
        return None, 'conflicting_policy_timing', True

    timing_activated = timing.get('activated_ms')
    if not is_non_neg_int(timing_activated) or timing_activated != activated_ms:
        return None, 'conflicting_policy_timing', True

    timing_observed = timing.get('observed_ms')
    if timing_observed is not None:
        if not is_non_neg_int(timing_observed):
            return None, 'conflicting_policy_timing', True
        if cur_observed_ms is not None and timing_observed != cur_observed_ms:
            return None, 'conflicting_policy_timing', True
        obs_to_act = timing.get('observed_to_activated_ms')
        if obs_to_act is not None and (not is_non_neg_int(obs_to_act) or obs_to_act != activated_ms - timing_observed):
            return None, 'conflicting_policy_timing', True

    timing_source_frame = timing.get('source_frame')
    if timing_source_frame is not None:
        if not is_non_neg_int(timing_source_frame):
            return None, 'conflicting_policy_timing', True
        if is_non_neg_int(cur_frame) and timing_source_frame != cur_frame:
            return None, 'conflicting_policy_timing', True

    own_press_ms, own_by_control, has_full_by_control, own_ok = _validate_own_press_fields(
        timing,
        activated_ms=activated_ms,
        timing_observed=timing_observed,
        has_first_edge=has_first_edge,
        first_edge_ms=first_edge_ms,
    )
    if not own_ok:
        return None, 'conflicting_policy_timing', False

    prior_reflex: dict[str, int] = {}
    prior_raw = timing.get('prior_reflex_presses')
    if prior_raw is not None:
        if not isinstance(prior_raw, dict):
            return None, 'conflicting_policy_timing', False
        for key, count in prior_raw.items():
            if not isinstance(key, str) or not key or not is_int(count) or count <= 0:
                return None, 'conflicting_policy_timing', False
            prior_reflex[key] = count
    has_prior_reflex = bool(prior_reflex)
    if has_prior_reflex and has_first_edge and first_edge_ms is None:
        return None, 'conflicting_policy_timing', False

    if has_first_edge and first_edge_ms is not None:
        if (own_press_ms is None or first_edge_ms < own_press_ms) and not has_prior_reflex and pointer_known and not has_pointer:
            return None, 'conflicting_policy_timing', False

    if has_disp_first_press:
        if (own_press_ms is not None or has_prior_reflex) and not disp_first_press:
            return None, 'conflicting_policy_timing', False
        for key, own_t in own_by_control.items():
            if key not in disp_first_press or disp_first_press[key] > own_t:
                return None, 'conflicting_policy_timing', False
            if disp_first_press[key] < own_t and key not in prior_reflex:
                return None, 'conflicting_policy_timing', False
        for key, phys_t in disp_first_press.items():
            if (own_press_ms is None or phys_t < own_press_ms) and key not in prior_reflex:
                return None, 'conflicting_policy_timing', False
        for key in prior_reflex:
            if key not in disp_first_press:
                return None, 'conflicting_policy_timing', False

    if has_disp_presses:
        for key, cnt in prior_reflex.items():
            if disp_presses.get(key, 0) < cnt:
                return None, 'conflicting_policy_timing', False
        if own_press_ms is None:
            if disp_presses != prior_reflex:
                return None, 'conflicting_policy_timing', False
        else:
            if sum(disp_presses.values()) < 1 + sum(prior_reflex.values()):
                return None, 'conflicting_policy_timing', False
            for key in own_by_control:
                if disp_presses.get(key, 0) < 1 + prior_reflex.get(key, 0):
                    return None, 'conflicting_policy_timing', False
            if has_full_by_control:
                for key, total in disp_presses.items():
                    if key not in own_by_control and prior_reflex.get(key, 0) != total:
                        return None, 'conflicting_policy_timing', False

    chunk_outcome, skipped_frame, skipped_policy, skipped_confirmed_ms, skipped_received_ms, skip_ok = (
        _validate_skipped_chunk(timing)
    )
    if not skip_ok:
        return None, 'conflicting_policy_timing', False

    pointer_proven_at_first_edge = bool(
        pointer_known
        and has_pointer
        and has_disp_first_press
        and has_first_edge
        and first_edge_ms is not None
        and (not disp_first_press or first_edge_ms < min(disp_first_press.values()))
    )

    return (
        AttributedTiming(
            own_press_ms=own_press_ms,
            has_prior_reflex=has_prior_reflex,
            pointer_known=pointer_known,
            has_pointer=has_pointer,
            pointer_proven_at_first_edge=pointer_proven_at_first_edge,
            chunk_outcome=chunk_outcome,
            skipped_frame=skipped_frame,
            skipped_policy=skipped_policy,
            skipped_confirmed_ms=skipped_confirmed_ms,
            skipped_received_ms=skipped_received_ms,
        ),
        None,
        False,
    )
