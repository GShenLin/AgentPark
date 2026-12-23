"""Prediction trials, readings, scheduled contacts, and pure guard receipt builders."""
from __future__ import annotations

from dataclasses import dataclass

from pydantic import Field, model_validator

from ..contracts import ComputerUseError
from .action_space import ActionChunk
from .interception import Choice
from .move_clock import Forecast, GuardPlan
from .move_playbook import MAX_COUNTER_BEATS, MoveCounter
from .policy import Contract

WRITER_TICK_MS = 8

APPOINTMENT_LIFECYCLES = frozenset({
    'scheduled', 'replaced', 'cancelled', 'dispatched',
    'dispatch_rejected', 'dispatched_unpressed', 'executed',
})
CANCEL_REASONS = frozenset({
    'replaced_earlier_due', 'replaced_epoch_changed', 'policy_published',
    'encounter_entered', 'measured_choices_retired', 'combat_observation_lost',
    'tactical_guard_cleared', 'preempted_by_key_prompt',
})


class Trial(Contract):
    rule: int = Field(ge=1, description='One available trial ID, for this drive only.')
    response: ActionChunk = Field(description='Your finite response when the named predictor fires.')

    @model_validator(mode='after')
    def valid(self):
        if self.response.repeat:
            raise ValueError('A prediction selects one finite response, never a repeating loop.')
        return self

    def authorize(self, controls, eligible: frozenset[int]):
        if self.rule not in eligible:
            raise ComputerUseError('No validated visual trial with that ID in this scene.')
        if not set(self.response.controls_used()).issubset(controls):
            raise ComputerUseError('Trial response exceeds the authorized controls.')


@dataclass(frozen=True)
class Reading:
    frame: int
    rule: int | None
    response: ActionChunk
    generation: int
    captured: float
    epoch: object
    choice: Choice | None = None
    sample_ms: int | None = None
    mechanic: int | None = None


@dataclass(frozen=True)
class Appointment:
    forecast: Forecast
    generation: int
    epoch: object
    due: float
    end: float
    lead: int
    plan: GuardPlan | MoveCounter | None = None
    per_move: bool = False
    appointment_id: int | None = None
    due_ms: int | None = None
    actor_frame: int | None = None


def appointment_ref(item: Appointment) -> dict:
    """Build an immutable-by-convention reference describing one scheduled appointment."""
    f = item.forecast
    ref: dict = {
        'appointment_id': item.appointment_id,
        'frame': f.frame,
        'policy': item.generation,
        'due_ms': item.due_ms if item.due_ms is not None else f.contact_ms - item.lead,
        'contact_ms': f.contact_ms,
        'lead_ms': item.lead,
    }
    if f.move is not None:
        ref['move'] = f.move
    if f.impact_key is not None:
        ref['impact_key'] = f.impact_key
    return ref


def clone_journal_value(value):
    """Deep-clone nested mutable containers used in journal snapshots."""
    if isinstance(value, dict):
        return {k: clone_journal_value(v) for k, v in value.items()}
    if isinstance(value, list):
        return [clone_journal_value(v) for v in value]
    if isinstance(value, set):
        return {clone_journal_value(v) for v in value}
    return value


def copy_journal_entry(entry: dict) -> dict:
    """Return a snapshot copy of an opportunity, retirement, or trial row with no aliased containers."""
    return {k: clone_journal_value(v) for k, v in entry.items()}


def guard_step_roles(chosen) -> tuple[tuple[int, str], ...]:
    """Return (beat_index, role) aligned 1:1 with chosen.response(directions).steps."""
    if isinstance(chosen, MoveCounter):
        roles: list[tuple[int, str]] = []
        for beat_index, beat in enumerate(chosen.beats):
            if beat.companion:
                roles.append((beat_index, 'companion'))
            roles.append((beat_index, 'primary'))
        return tuple(roles)
    roles = []
    if getattr(chosen, 'companion', None):
        roles.append((0, 'companion'))
    roles.append((0, 'primary'))
    return tuple(roles)


def _positive_int(value) -> int:
    return value if (not isinstance(value, bool) and isinstance(value, int) and value > 0) else 0


def trial_primary_controls(event: dict) -> set[str]:
    """Primary controls of the response actually chosen for a timed_guard trial."""
    control = event.get('control')
    if not isinstance(control, str) or not control:
        return set()
    primary = {control}
    if not event.get('used_fallback'):
        raw_controls = event.get('guard_controls')
        if isinstance(raw_controls, (list, tuple, set, frozenset)):
            primary.update(k for k in raw_controls if isinstance(k, str) and k)
    return primary


def _ambiguous_shared_companion(event: dict, primary: set[str]) -> str | None:
    """Return beat-0 companion when it also appears as another beat's primary without per-beat evidence."""
    companion = event.get('companion')
    if (not event.get('used_fallback')
            and isinstance(companion, str) and companion
            and companion != event.get('control')
            and companion in primary):
        return companion
    return None


def _trial_beat_limit(event: dict) -> int:
    """Upper exclusive beat bound capped by MAX_COUNTER_BEATS."""
    if event.get('used_fallback'):
        return 1
    if 'beats' in event and event.get('beats') is not None:
        return min(_positive_int(event.get('beats')), MAX_COUNTER_BEATS)
    if not event.get('guard_controls'):
        return 1
    return MAX_COUNTER_BEATS


def trial_primary_press_count(event: dict) -> int:
    """Count physical primary-role down presses for a timed_guard trial."""
    primary = trial_primary_controls(event)
    presses = event.get('presses')
    if not primary or not isinstance(presses, dict) or not presses:
        return 0
    if 'primary_presses' in event:
        recorded = event.get('primary_presses')
        if not isinstance(recorded, dict) or not recorded:
            return 0
        total = 0
        for key, count in recorded.items():
            if key not in primary:
                continue
            role_count = _positive_int(count)
            raw_count = _positive_int(presses.get(key))
            if role_count > 0 and raw_count >= role_count:
                total += role_count
        return total
    ambiguous_companion = _ambiguous_shared_companion(event, primary)
    return sum(
        _positive_int(presses.get(key))
        for key in primary
        if key != ambiguous_companion
    )


def trial_primary_pressed(event: dict) -> bool:
    """True only when a primary control of the actually chosen response received a down edge."""
    return trial_primary_press_count(event) > 0


def trial_first_primary_pressed(event: dict) -> bool:
    """True only when beat 0's primary control received a physical down edge."""
    control = event.get('control')
    if not isinstance(control, str) or not control:
        return False
    presses = event.get('presses')
    if not isinstance(presses, dict) or _positive_int(presses.get(control)) <= 0:
        return False
    if 'primary_beats' in event:
        beats = event.get('primary_beats')
        if not isinstance(beats, (list, tuple)) or not any(
            not isinstance(b, bool) and isinstance(b, int) and b == 0 for b in beats
        ):
            return False
    if 'primary_presses' in event:
        recorded = event.get('primary_presses')
        if not isinstance(recorded, dict):
            return False
        role_count = _positive_int(recorded.get(control))
        if role_count <= 0 or _positive_int(presses.get(control)) < role_count:
            return False
        if 'primary_beats' not in event and _trial_beat_limit(event) > 1:
            return False
        return True
    return trial_primary_press_count(event) > 0 and _positive_int(presses.get(control)) > 0


def trial_primary_yield_counts(event: dict) -> dict[str, int]:
    """Count primary-role yield reasons for a timed_guard trial, per beat when recorded."""
    primary = trial_primary_controls(event)
    if not primary:
        return {}
    first_control = event['control']
    beat_limit = _trial_beat_limit(event)
    if beat_limit <= 0:
        return {}
    if 'primary_yielded' in event:
        recorded = event.get('primary_yielded')
        if not isinstance(recorded, list) or not recorded:
            return {}
        counts: dict[str, int] = {}
        seen_beats: set[int] = set()
        for item in recorded:
            if not isinstance(item, dict):
                continue
            beat = item.get('beat')
            control = item.get('control')
            reason = item.get('reason')
            if isinstance(beat, bool) or not isinstance(beat, int) or not (0 <= beat < beat_limit):
                continue
            if not isinstance(control, str) or control not in primary:
                continue
            if beat == 0 and control != first_control:
                continue
            if not isinstance(reason, str) or not reason:
                continue
            if beat in seen_beats:
                continue
            seen_beats.add(beat)
            counts[reason] = counts.get(reason, 0) + 1
        return counts
    yielded = event.get('yielded')
    if not isinstance(yielded, dict) or not yielded:
        return {}
    allowed = {first_control} if len(primary) > beat_limit else primary
    ambiguous_companion = _ambiguous_shared_companion(event, allowed)
    counts = {}
    for key, reason in yielded.items():
        if key in allowed and key != ambiguous_companion and isinstance(reason, str) and reason:
            counts[reason] = counts.get(reason, 0) + 1
    return counts


def is_preemptable_reflex(active, plan, per_move: bool, now: float, control: str) -> bool:
    """True when an active reflex chunk may yield to an incoming timed guard."""
    if not ((plan.interrupt or per_move) and active and active.event):
        return False
    cue_yieldable = (
        active.cue is not None
        and (
            active.cue.below is not None
            or (now - active.started_at) * 1000 >= (
                active.cue.priority_ms if active.cue.priority_ms is not None
                else min(350.0, active.chunk.duration_ms * 0.5)
            )
        )
    )
    return bool(
        active.reason in ('after_clear', 'intercept', 'visual_trial', 'confirmed_loss')
        or (active.reason == 'timed_guard' and active.event.get('presses'))
        or active.repeated_tail(now, control)
        or cue_yieldable
    )


def build_offer_entry(f: Forecast, generation: int, *, actor_frame: int | None,
                      plan, custom, use_custom: bool) -> dict:
    """Create the base journal entry for a guard contact opportunity."""
    entry = dict(frame=f.frame, move=f.move, policy=generation, horizon_ms=f.contact_ms - f.ms,
                 actor_frame=actor_frame,
                 plan_source='per_move' if use_custom else 'guard' if plan else 'none')
    if plan:
        entry['control'] = plan.control
    if use_custom:
        entry['per_move_counter'] = True
        if custom.multi_beat:
            entry.update(beats=len(custom.beats), guard_controls=sorted({b.control for b in custom.beats}))
    return entry


def build_guard_trial_event(item: Appointment, plan, signal, now: float, *, actor_frame: int | None) -> dict:
    """Create the timed_guard trial event record emitted when an appointment reaches dispatch."""
    f = item.forecast
    event = dict(frame=f.frame, policy=item.generation, reason='timed_guard', rule=None, actor_frame=actor_frame,
                 experimental=not f.validated, sample_ms=f.ms, move=f.move, predicted_ms=f.contact_ms,
                 lead_ms=item.lead, earliest_ms=int(plan.earliest_ms), latest_ms=int(plan.latest_ms),
                 hold_ms=plan.hold_ms, control=plan.control, companion=plan.companion,
                 state='active', presses={}, scheduler_delay_ms=round((now - item.due) * 1000, 2))
    if item.per_move:
        event['per_move_counter'] = True
        if isinstance(plan, MoveCounter) and plan.multi_beat:
            event.update(beats=len(plan.beats), guard_controls=sorted({b.control for b in plan.beats}))
    if f.impact_key:
        event['impact_key'] = f.impact_key
    resources = getattr(signal.match, 'resources', None) or ()
    bars = {r.index: r.level for r in resources if r.level is not None}
    if bars:
        event['bars_before'] = bars
    return event


def record_trial_bars(history, ms: int, resources, *, level: float | None = None) -> None:
    """Record pre/post-contact HUD bar and calibrated HP levels on pressed timed_guard trials."""
    if not history:
        return
    levels = {r.index: r.level for r in (resources or ()) if r.level is not None}
    if not levels and level is None:
        return
    for event in reversed(history):
        if event.get('reason') != 'timed_guard':
            continue
        pred = event.get('predicted_ms')
        if pred is None or ms - pred > 500:
            break
        if not event.get('presses'):
            continue
        if levels:
            if 'bars_before' not in event and ms <= pred:
                event['bars_before'] = dict(levels)
            elif 'bars_before' in event and 'bars_after' not in event and ms >= pred + 180:
                event['bars_after'] = dict(levels)
                event['bar_deltas'] = {
                    k: round(levels[k] - event['bars_before'][k], 4)
                    for k in event['bars_before'] if k in levels
                }
        if level is not None:
            if 'hp_before' not in event and ms <= pred:
                event['hp_before'] = round(level, 4)
            elif 'hp_before' in event and 'hp_after' not in event and ms >= pred + 180:
                event['hp_after'] = round(level, 4)
                event['hp_delta'] = round(level - event['hp_before'], 4)


__all__ = [
    'APPOINTMENT_LIFECYCLES',
    'Appointment',
    'CANCEL_REASONS',
    'Reading',
    'Trial',
    'WRITER_TICK_MS',
    'appointment_ref',
    'build_guard_trial_event',
    'build_offer_entry',
    'clone_journal_value',
    'copy_journal_entry',
    'guard_step_roles',
    'is_preemptable_reflex',
    'record_trial_bars',
    'trial_first_primary_pressed',
    'trial_primary_controls',
    'trial_primary_press_count',
    'trial_primary_pressed',
    'trial_primary_yield_counts',
]
