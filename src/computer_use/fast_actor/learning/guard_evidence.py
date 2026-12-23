"""Unified guard receipt matching and bounded outcome summaries for review consumers."""
from __future__ import annotations

from collections import Counter

from ...realtime.horizon_contracts import (
    trial_primary_controls,
    trial_primary_press_count,
    trial_primary_pressed,
    trial_primary_yield_counts,
)
from ...realtime.move_clock import Forecast
from .recording_types import Clip

MAX_GUARD_RETIREMENTS = 6

_REF_KEYS = (
    'appointment_id', 'frame', 'move', 'impact_key', 'due_ms',
    'contact_ms', 'policy', 'captured_ms', 'control', 'measuring',
)
_SUBSTANTIVE_OUTCOME_KEYS = frozenset({
    'lifecycle', 'opportunity_status', 'cancel_reason', 'replaced_by',
    'cancelled_by', 'blocked_by', 'trial_state', 'yielded', 'yielded_primary', 'used_fallback',
})


def _compact_ref(ref: dict) -> dict:
    out = {k: ref[k] for k in _REF_KEYS if k in ref and ref[k] is not None}
    if 'next_guard_control' in ref:
        out['next_guard_control'] = ref['next_guard_control']
    return out


def _matches_identity(record: dict, forecast: Forecast) -> bool:
    if forecast.impact_key is not None:
        return record.get('impact_key') == forecast.impact_key and record.get('move') is None
    return record.get('move') == forecast.move and not record.get('impact_key')


def _opportunity_matches(opp: dict, forecast: Forecast) -> bool:
    if opp.get('frame') != forecast.frame or not _matches_identity(opp, forecast):
        return False
    horizon = opp.get('horizon_ms')
    if horizon is not None and horizon != forecast.contact_ms - forecast.ms:
        return False
    return True


def _trial_matches_identity(trial: dict, forecast: Forecast) -> bool:
    if trial.get('frame') != forecast.frame or not _matches_identity(trial, forecast):
        return False
    pred = trial.get('predicted_ms')
    if pred is not None and pred != forecast.contact_ms:
        return False
    return True


class GuardEvidenceIndex:
    """Resolve each Forecast to its own opportunity and timed_guard trial without frame hijacking."""

    def __init__(self, clip: Clip):
        self._opps_by_frame: dict[int, list[dict]] = {}
        self._claimed_appointments: set[int] = set()
        for opp in clip.opportunities:
            frame = opp.get('frame')
            if frame is not None:
                self._opps_by_frame.setdefault(frame, []).append(opp)
            appt_id = opp.get('appointment_id')
            if appt_id is not None:
                self._claimed_appointments.add(appt_id)

        self._trials_by_appointment: dict[int, dict] = {}
        self._trials_by_frame: dict[int, list[dict]] = {}
        for trial in clip.trials:
            if trial.get('reason') != 'timed_guard':
                continue
            frame = trial.get('frame')
            if frame is not None:
                self._trials_by_frame.setdefault(frame, []).append(trial)
            appt_id = trial.get('appointment_id')
            if appt_id is not None:
                self._trials_by_appointment[appt_id] = trial

    def match(self, forecast: Forecast) -> tuple[dict | None, dict | None]:
        opp = self._match_opportunity(forecast)
        trial = self._match_trial(forecast, opp)
        return opp, trial

    def pressed(self, forecast: Forecast) -> bool:
        _, trial = self.match(forecast)
        return bool(trial is not None and trial_primary_pressed(trial))

    def _match_opportunity(self, forecast: Forecast) -> dict | None:
        matches = [o for o in self._opps_by_frame.get(forecast.frame, ()) if _opportunity_matches(o, forecast)]
        if not matches:
            return None
        # Prefer a real scheduled appointment when multiple offers share the same forecast identity.
        scheduled = [o for o in matches if o.get('appointment_id') is not None]
        if scheduled:
            return scheduled[-1]
        planned = [o for o in matches if o.get('status') == 'scheduled']
        return planned[-1] if planned else matches[-1]

    def _match_trial(self, forecast: Forecast, opp: dict | None) -> dict | None:
        if opp is not None:
            appt_id = opp.get('appointment_id')
            if appt_id is not None:
                if opp.get('lifecycle') in ('replaced', 'cancelled'):
                    return None
                trial = self._trials_by_appointment.get(appt_id)
                if trial is not None and _trial_matches_identity(trial, forecast):
                    return trial
                return None
            if opp.get('status') not in (None, 'scheduled'):
                return None
        matches = [
            t for t in self._trials_by_frame.get(forecast.frame, ())
            if _trial_matches_identity(t, forecast)
            and (t.get('appointment_id') is None or t['appointment_id'] not in self._claimed_appointments)
        ]
        if not matches:
            return None
        pressed = [t for t in matches if trial_primary_pressed(t)]
        return pressed[-1] if pressed else matches[-1]


def build_guard_outcome(opp: dict | None, trial: dict | None) -> dict | None:
    """Build a compact grounded disposition for one candidate phase; None if no outcome evidence."""
    out: dict = {}
    if opp is not None:
        if opp.get('appointment_id') is not None:
            out['appointment_id'] = opp['appointment_id']
        if opp.get('lifecycle'):
            out['lifecycle'] = opp['lifecycle']
        elif opp.get('status') and opp['status'] != 'scheduled':
            out['opportunity_status'] = opp['status']
        if opp.get('cancel_reason'):
            out['cancel_reason'] = opp['cancel_reason']
        if isinstance(opp.get('replaced_by'), dict):
            ref = _compact_ref(opp['replaced_by'])
            if ref:
                out['replaced_by'] = ref
        if isinstance(opp.get('cancelled_by'), dict):
            ref = _compact_ref(opp['cancelled_by'])
            if ref:
                out['cancelled_by'] = ref
        if isinstance(opp.get('blocked_by'), dict):
            ref = _compact_ref(opp['blocked_by'])
            if ref:
                out['blocked_by'] = ref
    if trial is not None:
        if 'appointment_id' not in out and trial.get('appointment_id') is not None:
            out['appointment_id'] = trial['appointment_id']
        if trial.get('state'):
            out['trial_state'] = trial['state']
        if trial.get('control'):
            out['control'] = trial['control']
        if trial.get('used_fallback'):
            out['used_fallback'] = True
        elif trial.get('guard_controls'):
            out['guard_controls'] = list(trial['guard_controls'])
        if trial.get('blocked_by'):
            out['blocked_by'] = trial['blocked_by']
            if trial.get('blocked_by_frame') is not None:
                out['blocked_by_frame'] = trial['blocked_by_frame']
        yielded = trial.get('yielded')
        if isinstance(yielded, dict) and yielded:
            out['yielded'] = dict(yielded)
        primary_yielded = trial_primary_yield_counts(trial)
        if primary_yielded:
            out['yielded_primary'] = primary_yielded
    elif opp is not None and opp.get('trial_state'):
        out['trial_state'] = opp['trial_state']
    if not (out.keys() & _SUBSTANTIVE_OUTCOME_KEYS):
        return None
    return out


def format_candidate_phase(forecast: Forecast, index: GuardEvidenceIndex) -> dict:
    """Build one review candidate_phases entry consistent with trial_primary_pressed."""
    opp, trial = index.match(forecast)
    row: dict = dict(
        frame=forecast.frame,
        move=forecast.move,
        subject=forecast.subject,
        source='impact' if forecast.impact_key else 'track' if forecast.subject is not None else 'appearance',
        matching_frame=forecast.peak_frame,
        region_ltrb_1000=forecast.region,
        score=forecast.score,
        predicted_contact_ms=forecast.contact_ms,
        guard_pressed=bool(trial is not None and trial_primary_pressed(trial)),
    )
    if forecast.impact_key is not None:
        row['impact_key'] = forecast.impact_key
    outcome = build_guard_outcome(opp, trial)
    if outcome is not None:
        row['guard_outcome'] = outcome
    return row


def summarize_guard_lifecycle(offers, trials, *, max_retirements: int = MAX_GUARD_RETIREMENTS) -> dict:
    """Compact clip-scoped lifecycle, cancellation, rejection, and yield counts when evidence exists."""
    summary: dict = {}
    lifecycles = Counter(o['lifecycle'] for o in offers if o.get('lifecycle'))
    if lifecycles:
        summary['lifecycles'] = dict(lifecycles)
    cancel_reasons = Counter(o['cancel_reason'] for o in offers if o.get('cancel_reason'))
    if cancel_reasons:
        summary['cancel_reasons'] = dict(cancel_reasons)

    trial_states: Counter[str] = Counter()
    seen_appts: set[int] = set()
    for trial in trials:
        if trial.get('appointment_id') is not None:
            seen_appts.add(trial['appointment_id'])
        if trial.get('state'):
            trial_states[trial['state']] += 1
    for opp in offers:
        if opp.get('trial_state') and (opp.get('appointment_id') is None or opp['appointment_id'] not in seen_appts):
            trial_states[opp['trial_state']] += 1
    if trial_states:
        summary['trial_states'] = dict(trial_states)

    blocked = Counter(t['blocked_by'] for t in trials if t.get('blocked_by'))
    if blocked:
        summary['blocked_by'] = dict(blocked)

    yielded_primary: Counter[str] = Counter()
    for trial in trials:
        yielded_primary.update(trial_primary_yield_counts(trial))
    if yielded_primary:
        summary['yielded_primary'] = dict(yielded_primary)

    retirements = []
    for opp in offers:
        if opp.get('lifecycle') not in ('replaced', 'cancelled'):
            continue
        item: dict = {}
        for key in ('appointment_id', 'frame', 'move', 'impact_key', 'lifecycle', 'cancel_reason'):
            if opp.get(key) is not None:
                item[key] = opp[key]
        if isinstance(opp.get('replaced_by'), dict):
            ref = _compact_ref(opp['replaced_by'])
            if ref:
                item['replaced_by'] = ref
        if isinstance(opp.get('cancelled_by'), dict):
            ref = _compact_ref(opp['cancelled_by'])
            if ref:
                item['cancelled_by'] = ref
        if item:
            retirements.append(item)
    if retirements:
        cap = max(1, max_retirements)
        summary['retirements'] = retirements[-cap:]
        if len(retirements) > cap:
            summary['omitted_earlier_retirements'] = len(retirements) - cap
    return summary
