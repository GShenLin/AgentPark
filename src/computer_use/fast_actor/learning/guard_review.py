"""Keep observed timing errors separate from evidence that a specific defense worked."""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from ...realtime.move_clock import Exposure, Move, Strike
from .recording import assisted
from .recording_types import Clip
from .strike_attribution import StrikeBatchAttribution, attribute_strike_batch
from .strike_matching import forecast_identity_key
from .strike_timing import distinct_simultaneous_subject, loss_segment


def audit_guards(
    clip: Clip,
    notes: Sequence[Strike],
    moves: Mapping[int, Move],
    digest: str,
    *,
    attribution: StrikeBatchAttribution | None = None,
    excluded_forecasts: frozenset[int] = frozenset(),
    record_exposures: bool = True,
) -> list[dict[str, Any]]:
    frames = {s.frame: s for s in clip.samples}
    batch = (
        attribution
        if attribution is not None
        else attribute_strike_batch(clip, frames, notes, known_moves=moves, excluded_forecasts=excluded_forecasts)
    )
    loss_by_frame = {loss.frame: loss for loss in clip.discrete_losses}
    reports = []
    used = set()
    for event in clip.trials:
        if event.get('reason') != 'timed_guard':
            continue
        frame = event['frame']
        f = next((p for p in clip.forecasts if p.frame == frame and p.move == event['move']), None)
        if not f or f.move not in moves or frame not in frames:
            continue
        row = dict(status='guard_audit', move=f.move, frame=frame, state=event['state'])
        reports.append(row)
        presses = [e for e in clip.inputs if e.down and not e.transferred and e.prediction_frame == frame
                   and e.policy == event['policy'] and e.key == event['control']]
        if not event['presses'] or len(presses) != 1 or event.get('yielded'):
            row['finding'] = 'no_isolated_press'
            continue
        press = presses[0].ms
        row.update(press_ms=press, target_ms=f.contact_ms - event['lead_ms'],
                   dispatch_error_ms=press - (f.contact_ms - event['lead_ms']))
        # Require a visible hit corroborated by a reliable same-segment discrete loss. Never join across cuts.
        f_seg = frames[frame].segment
        fk = forecast_identity_key(f)
        if frame in excluded_forecasts or fk in batch.contested_forecast_items:
            row['finding'] = 'ambiguous_or_no_hit'
            continue
        owner_idx = batch.forecast_item_owners.get(fk)
        candidate_indices = (
            (owner_idx,)
            if owner_idx is not None
            else tuple(idx for idx in batch.resolutions if idx not in batch.strike_forecasts)
        )
        contacts = []
        for idx in candidate_indices:
            res = batch.resolutions.get(idx)
            if res is None or res.uncertain or res.basis != 'discrete_loss' or len(res.loss_frames) != 1:
                continue
            note = notes[idx]
            if owner_idx is None and note.move == f.move:
                continue
            loss = loss_by_frame.get(res.loss_frames[0])
            if (loss is None or note.outcome != 'hit' or note.contact in used
                    or frames[note.windup].segment != f_seg or frames[note.contact].segment != f_seg
                    or loss_segment(clip, frames, loss) != f_seg):
                continue
            if distinct_simultaneous_subject(clip, frames, note, frames[note.windup], f):
                continue
            if (abs(frames[note.contact].ms - loss.at_ms) <= 65
                    and frames[note.windup].ms - 120 <= f.ms < loss.at_ms <= f.contact_ms + 120):
                contacts.append((note, loss))
        if len(contacts) != 1:
            row['finding'] = 'ambiguous_or_no_hit'
            continue
        note, loss = contacts[0]
        used.add(note.contact)
        if assisted(clip, min(f.ms, press), loss.at_ms + 150):
            row['finding'] = 'shared_or_incomplete'
            continue
        same = note.move == f.move
        row.update(finding='same_move' if same else 'identity_unconfirmed', observed_name=note.name,
                   predicted_ms=f.contact_ms, drop_ms=loss.at_ms, lead_before_drop_ms=loss.at_ms - press,
                   drop_minus_prediction_ms=loss.at_ms - f.contact_ms)
        # This is a timing exposure, not a completed action or an outcome label.
        if record_exposures:
            move = moves[f.move]
            move.exposures = (move.exposures + [Exposure(
                source=digest, control=event['control'], companion=event.get('companion'), hold_ms=event['hold_ms'],
                requested_ms=event['lead_ms'], actual_ms=loss.at_ms - press, same_move=same,
                complete=event['state'] == 'finished')])[-16:]
    return reports
