"""Separate recognition, contact timing and intervention evidence across independent clips."""
from __future__ import annotations

from collections import deque

import numpy as np
from pydantic import ConfigDict, Field

from ...realtime.move_clock import Move, Prefix, Strike, TimingResult
from ...realtime.prefix_match import GRID, TEMPOS, feature, sequence, similarity
from ...realtime.policy import Contract
from ...realtime.impact import TimingExperiment
from .recording import assisted
from .guard_review import audit_guards
from .view_learning import learn_view, update_source

INSTRUCTIONS = (
    ' The constraint on loss-based contact applies only to designs. Label strikes independently of meter drops, include every distinct clear phase or []. '
    'Prefer reusing an existing move ID from move_catalog whenever the opponent and attack animation match '
    'the same core move (even from a different camera angle or range), instead of creating near-duplicate synonym names. '
    'Only create a new move (move=null) for a genuinely distinct attack pattern. Pick windup at a characteristic visible pose before contact, with a '
    'normalized 0..1000 box covering the moving opponent and tool. Contact is the closest displayed visual impact or '
    'closest pass even if avoided. Include misses, evasions and successful defenses. '
    'Perfect requires a distinctive, verified precision-defense effect (e.g. parry flash/deflection with '
    'no HP drop and no stamina/guard-bar drain when bar_deltas are reported). Guard requires visible block '
    'feedback (or normal block with stamina drain). Evade requires a visible evasive maneuver leaving the attack path. A passive miss '
    'is not an evade. Unchanged health or a key alone proves neither. Use unknown or clear=false when unsure. '
    'Classify from pictures before considering any predicted timestamps. Never label scenery as attacks. '
    'In false_alarms cite only listed candidate frame IDs where surrounding images rule out that '
    'attack phase. No damage is not a false alarm. Leave ambiguous or incomplete intervals out.'
)


def constrain_strikes(schema, displayed):
    fields = schema['$defs']['Strike']['properties']
    for key in ('windup', 'contact'):
        fields[key]['enum'] = displayed
    # Strict structured outputs require every property even if the offline constructor permits omission.
    for key in ('strikes', 'false_alarms'):
        schema['properties'][key].pop('default', None)
        if key not in schema['required']:
            schema['required'].append(key)


def prefix_from(clip, note, windup, contact, digest, features, *, contact_ms=None):
    target_ms = contact.ms if contact_ms is None else contact_ms
    lead = target_ms-windup.ms
    if not 80 <= lead <= 2000 or windup.segment != contact.segment:
        return None, 'discontinuous_or_outside_horizon'
    if not features:
        history = deque(maxlen=48)
        prev = None
        for sample in clip.samples:
            if prev and (prev.segment != sample.segment or sample.ms-prev.ms > 100):
                history.clear()
            prev = sample
            history.append((sample.ms, feature(sample.decode())))
            features[sample.frame] = {t: sequence(history, t) for t in TEMPOS}
    view = features[windup.frame][1.]
    if view is None:
        return None, 'missing_preceding_frames'
    crop = view[note.box.slice(GRID[::-1])]
    height, width = crop.shape[:2]
    if min(height, width) < 4 or np.std(crop[:, :, 3]) < 4.:
        return None, 'insufficient_motion'
    # Hard negatives in the same sequence exclude the labelled attack. They are
    # calibration data only. No part of this sequence validates the new template.
    negatives = [similarity(candidate, crop) for s in clip.samples
                 if s.ms < windup.ms-240 or s.ms > target_ms+150
                 for candidate in features[s.frame].values() if candidate is not None]
    # Short clips may lack neutral footage. Also challenge the prefix with
    # temporally scrambled poses, where no true preparation exists.
    for candidate in features[windup.frame].values():
        if candidate is not None:
            reverse = candidate[:, :, [2, 1, 0, 3]].copy()
            reverse[:, :, 3] = 255-reverse[:, :, 3]
            negatives.append(similarity(reverse, crop))
    if len(negatives) < 6:
        return None, 'insufficient_context'
    # Max over translations has a different null distribution at each crop size.
    # Explore the extreme tail in observation-only mode. An independently
    # confirmed match sets the execution threshold on this exact prefix.
    threshold = max(1.e-6, float(np.quantile(negatives, .999)))
    if threshold >= 1.:
        return None, 'ambiguous_background'
    return Prefix(source=f'{digest}:motion:{windup.frame}:{contact.frame}', width=width, height=height, lead_ms=lead,
                  threshold=threshold, features=crop.tobytes().hex()), None


def outcome(clip, forecast, note, at, windup, move):
    event = next((e for e in clip.trials if e.get('reason') == 'timed_guard'
                  and e['frame'] == forecast.frame
                  and (e['move'] == move.number or (forecast.impact_key and e.get('impact_key') == forecast.impact_key))), None)
    if event is None:
        return 'observation_only'
    if not event['presses'] or event.get('yielded') or event['state'] not in ('finished', 'interrupted'):
        return 'incomplete_dispatch'
    control, companion = event['control'], event.get('companion')
    expected = {control, companion} if companion else {control}
    presses = [e for e in clip.inputs if e.prediction_frame == forecast.frame
               and e.down and not e.transferred and e.key in expected and e.policy == event['policy']]
    if len(presses) != len(expected) or {e.key for e in presses} != expected:
        return 'incomplete_chord' if companion else 'shared_or_incomplete'
    start, press = min(e.ms for e in presses), max(e.ms for e in presses)
    if event['state'] == 'interrupted' and any(
            not e.down and e.key in expected and start <= e.ms < at for e in clip.inputs):
        return 'incomplete_dispatch'
    if assisted(clip, min(start, windup.ms), at+150):
        return 'shared_or_incomplete'
    held = set()
    for edge in clip.inputs:
        if edge.key == 'move_relative':
            continue
        if edge.ms < start:
            (held.add if edge.down else held.discard)(edge.key)
        elif not edge.down and edge.ms <= start + 40:
            # Preempted base/movement keys release on or right after guard onset.
            held.discard(edge.key)
    if held or press > at or any(e.down and e.key != 'move_relative' and e not in presses
                                 and e.prediction_frame != forecast.frame
                                 and start <= e.ms <= at for e in clip.inputs):
        return 'late_or_confounded'
    if companion and any(not e.down and e.key in expected and start <= e.ms < press for e in clip.inputs):
        return 'incomplete_chord'
    if note.outcome not in ('guard', 'perfect', 'hit', 'evade'):
        return 'not_a_guard_test'
    if note.outcome != 'hit' and any(abs(loss.at_ms-at) <= 100 for loss in clip.losses):
        return 'conflicting_feedback'
    recorded_outcome = note.outcome
    if recorded_outcome == 'guard':
        deltas = event.get('bar_deltas') or {}
        hp_delta = event.get('hp_delta')
        if deltas and all(v >= -0.01 for v in deltas.values()) and (hp_delta is None or hp_delta >= -0.005):
            recorded_outcome = 'perfect'
    move.trials.append(TimingResult(control=control, companion=companion, hold_ms=event['hold_ms'],
                                   requested_ms=event['lead_ms'], actual_ms=at-press, result=recorded_outcome))
    del move.trials[:-48]
    return recorded_outcome


def link_timing(clip, contact, move, row):
    """Resolve a damage worker's anonymous proposal only with a clear visual label."""
    frames = {s.frame: s for s in clip.samples}
    losses = {loss.frame for loss in clip.discrete_losses}
    candidates = [s for s in clip.studies if s.timing and s.frame in losses and s.frame in frames
                  and frames[s.frame].segment == contact.segment and abs(s.at_ms-contact.ms) <= 65]
    if len(candidates) != 1:
        row['timing_link'] = 'missing_or_ambiguous_impact'
        return
    timing = candidates[0].timing
    observed = timing.evidence
    row.update(impact_key=observed.key, timing_link=timing.next_test)
    if (timing.target_lead_ms is None or not observed.response or observed.overlap
            or observed.missing_companion or any(t.key == observed.key for t in move.timing_experiments)):
        return
    move.timing_experiments.append(TimingExperiment(key=observed.key, response=observed.response,
        lead_ms=timing.target_lead_ms, finding=timing.finding, next_test=timing.next_test))
    row['proposed_lead_ms'] = timing.target_lead_ms


class MotorMemory(Contract):
    model_config = ConfigDict(frozen=False, validate_assignment=True)
    moves: list[Move] = Field(default_factory=list)
    revision: int = 0
    serial: int = 0
    refuted_impacts: list[str] = Field(default_factory=list)
    reviewed: list[str] = Field(default_factory=list, max_length=64)

    def index(self):
        return [dict(id=m.number, name=m.name, validated=m.validated) for m in self.moves]

    def describe(self, selected=None):
        return [dict(id=m.number, name=m.name, validated=m.validated, observed_leads_ms=[p.lead_ms for p in m.prefixes],
                     tracked_views=len(m.views), verified_matches=len(m.residuals), rejected=m.rejected, correction_ms=m.correction_ms,
                     timing_experiments=len(m.timing_experiments),
                     next_test=m.timing_experiments[-1].model_dump(exclude={'key'}) if m.timing_experiments else None,
                     counter=m.counter.model_dump() if m.counter else None,
                     recent_exposures=[e.model_dump(exclude={'source'}) for e in m.exposures[-2:]],
                     recent_trials=[t.model_dump() for t in m.trials[-3:]]) for m in (self.moves if selected is None else selected)]

    def install_counter(self, move_id: int, counter) -> bool:
        target = next((m for m in self.moves if m.number == move_id), None)
        if target is None:
            return False
        target.counter = counter
        return True

    def advance(self, clip, notes: list[Strike], digest: str, false_alarms=()):
        if not clip.samples or digest in self.reviewed:
            return []
        self.revision += 1
        self.reviewed.append(digest)
        del self.reviewed[:-64]
        existing = {m.number: m for m in self.moves}
        frames = {s.frame:s for s in clip.samples}
        changes, features, matched, contacts = [], {}, set(), set()
        for f in clip.forecasts:
            if f.frame not in false_alarms or f.contact_ms > clip.samples[-1].ms:
                continue
            if f.impact_key:
                if f.impact_key not in self.refuted_impacts:
                    self.refuted_impacts.append(f.impact_key)
                changes.append(dict(impact_key=f.impact_key, frame=f.frame, status='refuted_impact', score=f.score))
                continue
            if f.move not in existing:
                continue
            matched.add(f.frame)
            move = existing[f.move]
            move.classify(False)
            update_source(move, f, False)
            changes.append(dict(move=f.move, frame=f.frame, status='refuted', score=f.score))
        for note in notes:
            row = dict(name=note.name, contact=note.contact, outcome=note.outcome, evidence=note.evidence)
            changes.append(row)
            a, b = frames.get(note.windup), frames.get(note.contact)
            if not note.clear or not a or not b or a.segment != b.segment or a.ms >= b.ms or b.frame in contacts:
                row.update(status='uncertain_or_outside_clip')
                continue
            contacts.add(b.frame)
            move = existing.get(note.move)
            if note.move is not None and move is None:
                row.update(status='unknown_identity')
                continue
            contact_ms = b.ms
            if note.outcome == 'hit':
                matching_losses = [loss for loss in clip.discrete_losses
                                   if loss.frame in frames and frames[loss.frame].segment == b.segment
                                   and abs(loss.at_ms - b.ms) <= 120]
                if len(matching_losses) == 1 and 80 <= matching_losses[0].at_ms - a.ms <= 2000:
                    contact_ms = matching_losses[0].at_ms
            if move:
                row['move'] = move.number
                forecasts = [f for f in clip.forecasts if f.move == move.number and f.frame not in matched
                             and f.frame in frames and frames[f.frame].segment == b.segment
                             and a.ms-300 <= f.ms < contact_ms]
                if forecasts:
                    f = min(forecasts, key=lambda event: abs(event.contact_ms-contact_ms))
                    matched.add(f.frame)
                    error = contact_ms-f.contact_ms
                    row.update(error_ms=error, predicted_ms=f.contact_ms, observed_ms=contact_ms)
                    if abs(error) <= 240:
                        update_source(move, f, True)
                        move.classify(True)
                        if abs(error) <= 180:
                            move.residuals.append(error + f.correction_ms)
                            del move.residuals[:-16]
                        row['timing_result'] = outcome(clip, f, note, contact_ms, a, move)
                    else:
                        move.classify(False)
                        row['timing_result'] = 'prediction_error'
                else:
                    imp_forecasts = [f for f in clip.forecasts if f.impact_key and f.frame not in matched
                                     and f.frame in frames and frames[f.frame].segment == b.segment
                                     and a.ms-300 <= f.ms < contact_ms and abs(contact_ms - f.contact_ms) <= 240]
                    if imp_forecasts:
                        f = min(imp_forecasts, key=lambda event: abs(event.contact_ms-contact_ms))
                        matched.add(f.frame)
                        row['timing_result'] = outcome(clip, f, note, contact_ms, a, move)
            prefix, reason = prefix_from(clip, note, a, b, digest, features, contact_ms=contact_ms)
            view, tracking = learn_view(clip, note, a, b, digest, contact_ms=contact_ms)
            row['tracking'] = tracking
            if not prefix and not view:
                row.update(status=reason)
                continue
            if not move:
                number = self.serial+1
                self.serial = number
                move = Move(number=number, name=note.name, prefixes=[prefix] if prefix else [],
                            views=[view] if view else [])
                self.moves.append(move)
            else:
                if view:
                    move.views.append(view)
                    move.views.sort(key=lambda v: v.verified, reverse=True)
                    del move.views[4:]
                if prefix:
                    move.prefixes.append(prefix)
                    move.prefixes.sort(key=lambda p: p.verified, reverse=True)
                    del move.prefixes[4:]
            if view:
                row['view'] = view.model_dump(exclude={'poses', 'source'})
            if note.outcome == 'hit':
                link_timing(clip, b, move, row)
            move.last_observed = self.revision
            row.update(status='calibrated' if move.validated else 'shadow', move=move.number,
                       lead_ms=(prefix or view).lead_ms, threshold=round((prefix or view).threshold, 3))
        changes.extend(audit_guards(clip, notes, existing, digest))
        self._prune_dead()
        self.moves.sort(key=lambda m: (m.validated, m.last_observed, m.number), reverse=True)
        return changes

    def _prune_dead(self):
        """Retire stale unvalidated false-alarm-only moves so dead templates do not crowd matching."""
        self.moves = [
            m for m in self.moves
            if (m.validated or m.trials or m.residuals or m.timing_experiments or m.counter
                or any(p.verified for p in (*m.prefixes, *m.views))
                or m.rejected < 4 or self.revision - m.last_observed < 8)
        ]

    def merge(self, source_id: int, target_id: int) -> bool:
        """Consolidate a duplicate unvalidated move into a canonical move without inventing credit."""
        if source_id == target_id:
            return False
        by_id = {m.number: m for m in self.moves}
        src, dst = by_id.get(source_id), by_id.get(target_id)
        if not src or not dst:
            return False
        seen_p = {p.source for p in dst.prefixes}
        for p in src.prefixes:
            if p.source not in seen_p:
                dst.prefixes.append(p)
        dst.prefixes.sort(key=lambda p: p.verified, reverse=True)
        del dst.prefixes[4:]
        seen_v = {v.source for v in dst.views}
        for v in src.views:
            if v.source not in seen_v:
                dst.views.append(v)
        dst.views.sort(key=lambda v: v.verified, reverse=True)
        del dst.views[4:]
        dst.residuals = (dst.residuals + src.residuals)[-16:]
        dst.exposures = (dst.exposures + src.exposures)[-16:]
        dst.trials = (dst.trials + src.trials)[-48:]
        seen_t = {t.key for t in dst.timing_experiments}
        for t in src.timing_experiments:
            if t.key not in seen_t:
                dst.timing_experiments.append(t)
        dst.last_observed = max(dst.last_observed, src.last_observed)
        self.moves = [m for m in self.moves if m.number != source_id]
        return True
