"""Immutable trial-pointer and edge-trial snapshots for opt-in frame/input diagnostics."""
from __future__ import annotations

from collections.abc import Mapping
from contextlib import nullcontext
import math
from types import MappingProxyType
from typing import Any

from .frame_trace_trial_plan import (
    GUARD_CONTROLS_SOURCE_CONTROL_ONLY,
    INVALID_BEATS_CODE,
    MAX_PLAN_ITEMS,
    apply_trial_plan_fields,
    snapshot_guard_controls,
)

EdgeTrialSnapshot = tuple[str | None, int | None, int | None, int | None, str | None, int | None]
_MAX_TRIAL_ITEMS = MAX_PLAN_ITEMS


def _is_strict_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_nonempty_str(value: Any) -> bool:
    return isinstance(value, str) and bool(value)


def _opt_int(value: Any) -> int | None:
    return value if _is_strict_int(value) else None


def _opt_float(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        out = float(value)
    except OverflowError:
        return None
    return out if math.isfinite(out) else None


def _opt_str(value: Any) -> str | None:
    return value if isinstance(value, str) else None


def _snapshot_beat_list(value: Any, *, limit: int = _MAX_TRIAL_ITEMS) -> list[int] | None:
    if not isinstance(value, list):
        return None
    return [item for item in list(value) if _is_strict_int(item) and item >= 0][:limit]


def _snapshot_yield_map(value: Any, *, limit: int = _MAX_TRIAL_ITEMS) -> tuple[dict[str, str] | None, int]:
    if not isinstance(value, dict):
        return None, 0
    pairs = sorted(
        ((k, v) for k, v in list(value.items()) if _is_nonempty_str(k) and _is_nonempty_str(v)),
        key=lambda item: item[0],
    )
    if not pairs:
        return None, 0
    kept = pairs[:limit]
    return dict(kept), len(pairs) - len(kept)


def _snapshot_count_map(value: Any, *, limit: int = _MAX_TRIAL_ITEMS) -> dict[str, int] | None:
    if not isinstance(value, dict):
        return None
    pairs = sorted(
        ((k, v) for k, v in list(value.items()) if _is_nonempty_str(k) and _is_strict_int(v) and v >= 0),
        key=lambda item: item[0],
    )
    return dict(pairs[:limit])


def _copy_scalars(src: Mapping[str, Any], out: dict[str, Any], int_keys: tuple[str, ...], str_keys: tuple[str, ...]) -> None:
    appt_id = _opt_int(src.get('appointment_id'))
    if appt_id is not None:
        out['appointment_id'] = appt_id
    for key in int_keys:
        if key in src:
            out[key] = _opt_int(src[key])
    for key in str_keys:
        if key in src:
            out[key] = _opt_str(src[key])


def _snapshot_primary_yielded(value: Any, *, limit: int = _MAX_TRIAL_ITEMS) -> tuple[list[dict[str, Any]] | None, int]:
    if not isinstance(value, list):
        return None, 0
    items: list[dict[str, Any]] = []
    for entry in list(value):
        if not isinstance(entry, dict):
            continue
        beat = entry.get('beat')
        control = entry.get('control')
        reason = entry.get('reason')
        if not (_is_strict_int(beat) and beat >= 0 and _is_nonempty_str(control) and _is_nonempty_str(reason)):
            continue
        items.append({'beat': beat, 'control': control, 'reason': reason})
    kept = items[:limit]
    return kept, len(items) - len(kept)


def _snapshot_appointment_ref(ref: Any) -> dict[str, Any] | None:
    if not isinstance(ref, Mapping):
        return None
    out = {k: val for k in ('appointment_id', 'frame', 'policy', 'move', 'due_ms', 'contact_ms', 'lead_ms')
           if k in ref and (val := _opt_int(ref[k])) is not None}
    if 'impact_key' in ref and (impact_key := _opt_str(ref['impact_key'])) is not None:
        out['impact_key'] = impact_key
    return out or None


def _snapshot_cancel_actor(actor: Any) -> dict[str, Any] | None:
    if not isinstance(actor, Mapping):
        return None
    out = {k: val for k in ('policy', 'frame', 'captured_ms') if k in actor and (val := _opt_int(actor[k])) is not None}
    if 'control' in actor and (control := _opt_str(actor['control'])) is not None:
        out['control'] = control
    if isinstance(actor.get('measuring'), bool):
        out['measuring'] = actor['measuring']
    if 'next_guard_control' in actor and (actor['next_guard_control'] is None or isinstance(actor['next_guard_control'], str)):
        out['next_guard_control'] = actor['next_guard_control']
    return out or None


def _snapshot_appointment(appt: Any) -> dict[str, Any]:
    f = appt.forecast
    out: dict[str, Any] = {}
    if getattr(appt, 'appointment_id', None) is not None:
        out['appointment_id'] = int(appt.appointment_id)
    out['frame'] = int(f.frame)
    if getattr(appt, 'generation', None) is not None:
        out['policy'] = int(appt.generation)
    out['move'] = _opt_int(f.move)
    out['impact_key'] = _opt_str(f.impact_key)
    if getattr(appt, 'due_ms', None) is not None:
        out['due_ms'] = int(appt.due_ms)
    out['contact_ms'] = int(f.contact_ms)
    out['lead_ms'] = int(appt.lead)
    plan = getattr(appt, 'plan', None)
    if plan is not None and getattr(plan, 'control', None) is not None:
        out['control'] = str(plan.control)
    out['per_move'] = bool(appt.per_move)
    return out


def _snapshot_opportunity(opp: Mapping[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    _copy_scalars(
        opp, out,
        ('frame', 'move', 'policy', 'lead_ms', 'due_ms', 'horizon_ms', 'available_ms', 'slack_ms'),
        ('impact_key', 'status', 'lifecycle', 'plan_source', 'control', 'cancel_reason', 'trial_state'),
    )
    if isinstance(opp.get('per_move_counter'), bool):
        out['per_move_counter'] = opp['per_move_counter']
    beats = _opt_int(opp.get('beats'))
    if beats is not None and beats >= 0:
        out['beats'] = beats
    if 'guard_controls' in opp:
        controls = snapshot_guard_controls(opp['guard_controls'])
        if controls is not None:
            out['guard_controls'] = controls
    if isinstance(opp.get('pressed'), bool):
        out['pressed'] = opp['pressed']
    for ref_key in ('replaces', 'blocked_by', 'replaced_by'):
        if ref_key in opp and (ref := _snapshot_appointment_ref(opp[ref_key])) is not None:
            out[ref_key] = ref
    if 'cancelled_by' in opp and (actor := _snapshot_cancel_actor(opp['cancelled_by'])) is not None:
        out['cancelled_by'] = actor
    return out


def _snapshot_retirement(receipt: Any) -> dict[str, Any] | None:
    if not isinstance(receipt, Mapping):
        return None
    out: dict[str, Any] = {}
    _copy_scalars(receipt, out, ('frame', 'policy', 'move', 'lead_ms', 'due_ms', 'contact_ms'), ('control', 'lifecycle', 'cancel_reason'))
    if 'impact_key' in receipt and receipt['impact_key'] is not None:
        out['impact_key'] = _opt_str(receipt['impact_key'])
    if isinstance(receipt.get('per_move'), bool):
        out['per_move'] = receipt['per_move']
    if (replaced_by := _snapshot_appointment_ref(receipt.get('replaced_by'))) is not None:
        out['replaced_by'] = replaced_by
    if (cancelled_by := _snapshot_cancel_actor(receipt.get('cancelled_by'))) is not None:
        out['cancelled_by'] = cancelled_by
    return out or None


def _snapshot_latest_trial(latest: Mapping[str, Any]) -> dict[str, Any]:
    summary: dict[str, Any] = {}
    _copy_scalars(
        latest, summary,
        ('frame', 'policy', 'rule', 'move', 'sample_ms', 'predicted_ms', 'lead_ms', 'first_press_delay_ms'),
        ('reason', 'state', 'impact_key', 'control', 'companion'),
    )
    if 'scheduler_delay_ms' in latest:
        summary['scheduler_delay_ms'] = _opt_float(latest['scheduler_delay_ms'])
    if isinstance(latest.get('per_move_counter'), bool):
        summary['per_move_counter'] = latest['per_move_counter']
    if 'blocked_by' in latest:
        blocked = latest['blocked_by']
        summary['blocked_by'] = (
            _snapshot_appointment_ref(blocked) if isinstance(blocked, Mapping) else _opt_str(blocked)
        )
    if 'yielded' in latest:
        yielded, omitted = _snapshot_yield_map(latest['yielded'])
        if yielded is not None:
            summary['yielded'] = yielded
            if omitted > 0:
                summary['yielded_omitted'] = omitted
    primary_yielded: list[dict[str, Any]] | None = None
    if 'primary_yielded' in latest:
        primary_yielded, py_omitted = _snapshot_primary_yielded(latest['primary_yielded'])
        summary['primary_yielded'] = primary_yielded
        if primary_yielded is not None and py_omitted > 0:
            summary['primary_yielded_omitted'] = py_omitted
    apply_trial_plan_fields(summary, latest, primary_yielded)
    if 'primary_presses' in latest:
        summary['primary_presses'] = _snapshot_count_map(latest['primary_presses'])
    if 'primary_beats' in latest:
        summary['primary_beats'] = _snapshot_beat_list(latest['primary_beats'])
    presses = latest.get('presses')
    if isinstance(presses, dict) and presses:
        keys = sorted(k for k in list(presses) if _is_nonempty_str(k))
        if keys:
            summary['presses_keys'] = keys
    return summary


def snapshot_trial_pointers(short, frame_seq: int) -> dict[str, Any] | None:
    """Capture immutable scalar pointers to active/latest guard trials and latest known retirement."""
    if short is None:
        return None
    out: dict[str, Any] = {}
    if short.trial is not None:
        out['armed_rule'] = int(short.trial.rule)
    if short.guard is not None:
        out['guard_control'] = str(short.guard.control)
    if short.appointment is not None:
        out['appointment'] = _snapshot_appointment(short.appointment)
    if short.pending is not None:
        p = short.pending
        out['pending'] = {
            'frame': int(p.frame),
            'rule': _opt_int(p.rule),
            'mechanic': _opt_int(p.mechanic),
            'generation': int(p.generation),
        }
    journal = getattr(short, 'guard_journal', None)
    if journal is not None:
        lock = getattr(journal, '_lock', None)
        with (lock if lock is not None else nullcontext()):
            opportunities = getattr(journal, 'opportunities', None)
            if opportunities:
                for opp in reversed(opportunities):
                    if opp.get('frame') == frame_seq:
                        out['opportunity'] = _snapshot_opportunity(opp)
                        break
                    if opp.get('frame', -1) < frame_seq:
                        break
            retirements = getattr(journal, 'recent_retirements', None)
            if retirements:
                latest_ret = _snapshot_retirement(retirements[-1])
                if latest_ret is not None:
                    out['latest_retirement'] = latest_ret
    if short.history:
        try:
            latest = short.history[-1]
        except IndexError:
            latest = None
        if latest is not None:
            out['latest_trial'] = _snapshot_latest_trial(latest)
    return out or None


def extract_edge_trial(reflex, event: dict[str, Any] | None) -> EdgeTrialSnapshot | None:
    """Copy immutable scalar trial/reflex linkage on the control thread with minimal overhead."""
    if event is not None:
        raw_reason = event.get('reason')
        reason = _opt_str(raw_reason) if _is_nonempty_str(raw_reason) else (
            _opt_str(getattr(reflex, 'reason', None)) if reflex is not None else None
        )
        return (
            reason,
            _opt_int(event.get('frame')),
            _opt_int(event.get('rule')),
            _opt_int(event.get('move')),
            _opt_str(event.get('impact_key')),
            _opt_int(event.get('appointment_id')),
        )
    if reflex is not None:
        reason = _opt_str(getattr(reflex, 'reason', None))
        if reason:
            return (reason, None, None, None, None, None)
    return None


def format_edge_trial(trial: EdgeTrialSnapshot | None) -> dict[str, Any] | None:
    if trial is None:
        return None
    reason, frame, rule, move, impact_key, appointment_id = trial
    payload: dict[str, Any] = {
        'reason': reason, 'frame': frame, 'rule': rule, 'move': move, 'impact_key': impact_key,
    }
    if appointment_id is not None:
        payload['appointment_id'] = appointment_id
    return payload


def _freeze_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        return MappingProxyType({str(k): _freeze_value(v) for k, v in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(_freeze_value(v) for v in value)
    return value


def _thaw_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {k: _thaw_value(v) for k, v in value.items()}
    if isinstance(value, tuple):
        return [_thaw_value(v) for v in value]
    return value


def freeze_trial_pointers(trials: Mapping[str, Any] | None) -> Mapping[str, Any] | None:
    return None if trials is None else _freeze_value(trials)


def thaw_trial_pointers(trials: Mapping[str, Any] | None) -> dict[str, Any] | None:
    return None if trials is None else _thaw_value(trials)
