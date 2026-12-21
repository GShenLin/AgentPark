"""Link a motion identity to a reviewed attack. A meter edge alone is not a label."""
from ...realtime.phase_match import NamedView, Study
from ...realtime.replay_kernel import fit


def learn_view(clip, note, windup, contact, digest, *, contact_ms=None):
    target_ms = contact.ms if contact_ms is None else contact_ms
    tracks = {g.number for s in clip.samples if s.segment == windup.segment and abs(s.ms-windup.ms) <= 60
              for g in s.subjects if note.box.contains(g.x, g.y)}
    if not tracks:
        return None, 'no_subject_in_labeled_region'
    study = min((s for s in clip.studies if abs(s.at_ms-target_ms) <= 100),
                key=lambda s: abs(s.at_ms-target_ms), default=None)
    if not study or not any(v.subject in tracks and v.lead_ms <= target_ms-windup.ms+120
                            for v in study.candidates):
        # Successful defenses and evasions have no required damage signal.
        data = dict(frame=contact.frame, at_ms=target_ms,
                    samples=[[s.ms, s.frame, [[t.number, t.views.hex()] for t in s.subjects if t.number in tracks]]
                             for s in clip.samples if s.segment == contact.segment
                             and target_ms-2300 <= s.ms < target_ms])
        study = Study.model_validate(fit(data, earliest=windup.ms-120))
    frames = {s.frame:s for s in clip.samples}
    options = []
    for view in study.candidates:
        if view.subject not in tracks or view.anchor not in frames:
            continue
        anchor = frames[view.anchor]
        if (anchor.segment != contact.segment or anchor.ms < windup.ms-120
                or not 80 <= target_ms-anchor.ms <= 2000):
            continue
        options.append(view)
    if not options:
        return None, 'no_separable_track'
    if len(options) > 1 and abs(options[0].margin-options[1].margin) < .04:
        return None, 'ambiguous_track'
    chosen = options[0]
    lead = target_ms-frames[chosen.anchor].ms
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
