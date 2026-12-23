"""Link a motion identity to a reviewed attack. A meter edge alone is not a label."""
from __future__ import annotations

from ...realtime.phase_match import NamedView, Study
from ...realtime.replay_kernel import fit
from .strike_timing import StrikeContactResolution


def _owned_study(clip, frames: dict, contact, target_ms: int, resolution: StrikeContactResolution) -> Study | None:
    """Reuse a cached Study only when it provably belongs to this strike on the same segment."""
    if resolution.uncertain:
        return None
    if resolution.basis == 'discrete_loss' and len(resolution.loss_frames) == 1:
        owned = resolution.loss_frames[0]
        return next(
            (s for s in clip.studies if s.frame == owned and s.frame in frames
             and frames[s.frame].segment == contact.segment and abs(s.at_ms - target_ms) <= 100),
            None,
        )
    if resolution.basis == 'visual':
        loss_frames = {loss.frame for loss in getattr(clip, 'discrete_losses', ())}
        return next(
            (s for s in clip.studies if s.frame == contact.frame and s.at_ms == target_ms
             and s.frame not in loss_frames and s.frame in frames
             and frames[s.frame].segment == contact.segment),
            None,
        )
    return None


def learn_view(clip, note, windup, contact, digest, *, resolution: StrikeContactResolution):
    target_ms = resolution.contact_ms
    tracks = {g.number for s in clip.samples if s.segment == windup.segment and abs(s.ms - windup.ms) <= 60
              for g in s.subjects if note.box.contains(g.x, g.y)}
    if not tracks:
        return None, 'no_subject_in_labeled_region'
    frames = {s.frame: s for s in clip.samples}
    study = _owned_study(clip, frames, contact, target_ms, resolution)
    if not study or not any(v.subject in tracks and v.lead_ms <= target_ms - windup.ms + 120
                            for v in study.candidates):
        # Successful defenses, evasions, and unowned/delayed drops fit independently on visible tracks.
        data = dict(frame=contact.frame, at_ms=target_ms,
                    samples=[[s.ms, s.frame, [[t.number, t.views.hex()] for t in s.subjects if t.number in tracks]]
                             for s in clip.samples if s.segment == contact.segment
                             and target_ms - 2300 <= s.ms < target_ms])
        study = Study.model_validate(fit(data, earliest=windup.ms - 120))
    options = []
    for view in study.candidates:
        if view.subject not in tracks or view.anchor not in frames:
            continue
        anchor = frames[view.anchor]
        if (anchor.segment != contact.segment or anchor.ms < windup.ms - 120
                or not 80 <= target_ms - anchor.ms <= 2000):
            continue
        options.append(view)
    if not options:
        return None, 'no_separable_track'
    if len(options) > 1 and abs(options[0].margin - options[1].margin) < .04:
        return None, 'ambiguous_track'
    chosen = options[0]
    lead = target_ms - frames[chosen.anchor].ms
    view = NamedView(**chosen.model_dump(exclude={'lead_ms'}), lead_ms=lead,
                     source=f'{digest}:track:{chosen.subject}:{chosen.anchor}')
    return view, 'replayed'


def update_source(move, forecast, accepted):
    # Each view is a separate hypothesis. Credit cannot transfer to a different camera angle.
    field = 'views' if forecast.subject is not None else 'prefixes'
    updated = []
    for item in getattr(move, field):
        if item.source == forecast.source:
            if accepted:
                bound = item.threshold + 0.2 * max(0., forecast.score - item.threshold)
            else:
                bound = forecast.score + 0.015
            item = item.model_copy(update=dict(verified=accepted, threshold=min(0.98, max(item.threshold, bound))))
        updated.append(item)
    setattr(move, field, updated)
