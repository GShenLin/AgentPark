"""Separate recognition, contact timing and intervention evidence across independent clips."""
from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import is_dataclass, replace

from pydantic import ConfigDict, Field

from ...realtime.move_clock import Move, Strike, TimingResult
from ...realtime.policy import Contract
from .prefix_learning import prefix_from
from .recording import assisted
from .recording_types import Clip
from .guard_review import audit_guards
from .strike_attribution import plan_advance_batch, rejected_batch_rows
from .strike_conflicts import source_digest
from .strike_timing import (
    ambiguous_contact_row,
    conflicting_prior_loss,
    link_timing,
    loss_segment,
)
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
    'attack phase. No damage is not a false alarm. Leave ambiguous or incomplete intervals out. '
    'Never place a candidate frame in false_alarms if strikes confirms the same move on the same segment matching its predicted contact window.'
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


def outcome(
    clip,
    forecast,
    note,
    at,
    windup,
    move,
    *,
    claimed_loss_frames: frozenset[int] = frozenset(),
    exact_claimed_loss_frames: frozenset[int] = frozenset(),
):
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
    frames = {s.frame: s for s in getattr(clip, 'samples', ())}
    seg = getattr(windup, 'segment', None)
    if seg is None and forecast.frame in frames:
        seg = frames[forecast.frame].segment
    if note.outcome != 'hit' and any(
            abs(loss.at_ms - at) <= 100 for loss in clip.losses
            if (seg is None or loss_segment(clip, frames, loss) == seg)
            and not (loss.decline_from is None and loss.frame in exact_claimed_loss_frames and loss.at_ms != at)):
        return 'conflicting_feedback'
    if conflicting_prior_loss(
            clip, frames, forecast, note, at, windup, press, claimed_loss_frames=claimed_loss_frames) is not None:
        return 'conflicting_prior_loss'
    move.trials.append(TimingResult(control=control, companion=companion, hold_ms=event['hold_ms'],
                                   requested_ms=event['lead_ms'], actual_ms=at-press, result=note.outcome))
    del move.trials[:-48]
    return note.outcome


def _admit_evidence(existing: list, incoming) -> list:
    """Keep every unique source without fixed truncation, preserving verified evidence."""
    by_source = {}
    order: list[str] = []
    for item in (*existing, *incoming):
        if item is None:
            continue
        prev = by_source.get(item.source)
        if prev is None:
            by_source[item.source] = item
            order.append(item.source)
        elif item.verified and not prev.verified:
            by_source[item.source] = item
    merged = [by_source[src] for src in order]
    merged.sort(key=lambda item: item.verified, reverse=True)
    return merged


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

    def advance(self, clip: Clip, notes: Sequence[Strike], digest: str, false_alarms: Iterable[int] = ()):
        if not clip.samples or digest in self.reviewed:
            return []
        existing = {m.number: m for m in self.moves}
        plan = plan_advance_batch(clip, notes, existing, self.refuted_impacts, digest, false_alarms)
        audit_clip = (
            replace(clip, trials=tuple(t for t in clip.trials if t.get('frame') not in plan.conflicted_alarms))
            if plan.conflicted_alarms and is_dataclass(clip) and getattr(clip, 'trials', ())
            else clip
        )
        if not plan.admitted:
            rows = rejected_batch_rows(clip, notes, plan, existing)
            rows.extend(
                audit_guards(
                    audit_clip, notes, existing, digest,
                    attribution=plan.batch, excluded_forecasts=plan.matched_alarm_frames, record_exposures=False,
                )
            )
            return rows
        self.revision += 1
        self.reviewed.append(digest)
        del self.reviewed[:-64]
        frames, batch = plan.frames, plan.batch
        credited_moves: set[int] = set()
        credited_sources: set[tuple[int, str]] = set()
        changes, features = [], {}
        seen_alarm_frames: set[int] = set()
        for f in clip.forecasts:
            if f.frame not in plan.alarm_frames or f.frame in seen_alarm_frames:
                continue
            if f.frame in plan.ambiguous_alarm_frames:
                seen_alarm_frames.add(f.frame)
                changes.append(dict(frame=f.frame, status='ambiguous_false_alarm'))
                continue
            if f.frame in plan.incomplete_alarm_frames:
                seen_alarm_frames.add(f.frame)
                changes.append(dict(frame=f.frame, status='incomplete_false_alarm'))
                continue
            target = plan.unique_alarm_targets.get(f.frame)
            if target is None:
                continue
            seen_alarm_frames.add(f.frame)
            if target.impact_key:
                if target.impact_key not in self.refuted_impacts:
                    self.refuted_impacts.append(target.impact_key)
                changes.append(dict(impact_key=target.impact_key, frame=target.frame, status='refuted_impact', score=target.score))
                continue
            if target.move not in existing:
                continue
            if target.frame in plan.conflicted_alarms:
                changes.append(dict(move=target.move, frame=target.frame, status='conflicting_false_alarm',
                                    score=target.score, conflicting_contact=plan.conflict_by_alarm[target.frame].contact))
                continue
            if digest and source_digest(target.source) == digest:
                changes.append(dict(move=target.move, frame=target.frame, status='same_source_clip', score=target.score))
                continue
            move = existing[target.move]
            move.classify(False)
            update_source(move, target, False)
            changes.append(dict(move=target.move, frame=target.frame, status='refuted', score=target.score))
        # Process strikes in canonical chronological order so Move state is invariant to notes permutation,
        # while emitting rows in the original notes order.
        strike_order = sorted(
            range(len(notes)),
            key=lambda idx: (
                frames[notes[idx].contact].ms if notes[idx].contact in frames else float('inf'),
                frames[notes[idx].windup].ms if notes[idx].windup in frames else float('inf'),
                notes[idx].contact,
                notes[idx].windup,
                idx,
            ),
        )
        strike_rows: dict[int, dict] = {}
        for strike_index in strike_order:
            note = notes[strike_index]
            row = dict(name=note.name, contact=note.contact, outcome=note.outcome, evidence=note.evidence)
            strike_rows[strike_index] = row
            reject_reason = batch.rejected.get(strike_index)
            if reject_reason is not None:
                if reject_reason == 'conflicting_false_alarm':
                    c = plan.conflict_by_strike[strike_index]
                    row.update(move=c.move, status='conflicting_false_alarm', conflicting_frame=c.forecast_frame,
                               error_ms=c.error_ms, predicted_ms=c.predicted_contact_ms, observed_ms=c.observed_contact_ms)
                else:
                    row.update(status=reject_reason)
                continue
            a, b = frames[note.windup], frames[note.contact]
            move = existing.get(note.move)
            claimed_by_others = batch.claimed_by_others(strike_index)
            exact_claimed_by_others = batch.exact_claimed_by_others(strike_index)
            resolution = batch.resolutions[strike_index]
            contact_ms = resolution.contact_ms
            f = batch.strike_forecasts.get(strike_index)
            if (q_res := plan.quarantined.get(strike_index)) is not None:
                row.update(ambiguous_contact_row(clip, q_res, move, f))
                continue
            if move:
                row['move'] = move.number
                same_clip = move.number in plan.same_clip_moves
                if f is not None and not f.impact_key:
                    error = contact_ms - f.contact_ms
                    row.update(error_ms=error, predicted_ms=f.contact_ms, observed_ms=contact_ms)
                    if same_clip or bool(digest and source_digest(f.source) == digest):
                        row['timing_result'] = 'same_source_clip'
                    elif abs(error) <= 240:
                        source_key = (move.number, f.source)
                        if source_key not in credited_sources:
                            update_source(move, f, True)
                            credited_sources.add(source_key)
                        if move.number not in credited_moves:
                            move.classify(True)
                            if abs(error) <= 180:
                                move.residuals.append(error + f.correction_ms)
                                del move.residuals[:-16]
                            credited_moves.add(move.number)
                        row['timing_result'] = outcome(
                            clip, f, note, contact_ms, a, move,
                            claimed_loss_frames=claimed_by_others,
                            exact_claimed_loss_frames=exact_claimed_by_others,
                        )
                    else:
                        move.classify(False)
                        row['timing_result'] = 'prediction_error'
                elif f is not None and f.impact_key and not same_clip:
                    row['timing_result'] = outcome(
                        clip, f, note, contact_ms, a, move,
                        claimed_loss_frames=claimed_by_others,
                        exact_claimed_loss_frames=exact_claimed_by_others,
                    )
            prefix, reason = prefix_from(clip, note, a, b, digest, features, contact_ms=contact_ms)
            view, tracking = learn_view(clip, note, a, b, digest, resolution=resolution)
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
                    move.views = _admit_evidence(move.views, (view,))
                if prefix:
                    move.prefixes = _admit_evidence(move.prefixes, (prefix,))
            if view:
                row['view'] = view.model_dump(exclude={'poses', 'source'})
            if note.outcome == 'hit':
                link_timing(clip, b, move, row, resolution)
            move.last_observed = self.revision
            row.update(status='calibrated' if move.validated else 'shadow', move=move.number,
                       lead_ms=(prefix or view).lead_ms, threshold=round((prefix or view).threshold, 3))
        changes.extend(strike_rows[idx] for idx in range(len(notes)))
        changes.extend(
            audit_guards(audit_clip, notes, existing, digest, attribution=batch, excluded_forecasts=plan.matched_alarm_frames)
        )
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
        dst.prefixes = _admit_evidence(dst.prefixes, src.prefixes)
        dst.views = _admit_evidence(dst.views, src.views)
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
