"""Keep observed timing errors separate from evidence that a specific defense worked."""
from ...realtime.move_clock import Exposure
from .recording import assisted


def audit_guards(clip, notes, moves, digest):
    frames = {s.frame: s for s in clip.samples}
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
        row.update(press_ms=press, target_ms=f.contact_ms-event['lead_ms'],
                   dispatch_error_ms=press-(f.contact_ms-event['lead_ms']))
        # Require a visible hit corroborated by a discrete meter event. Never join across cuts.
        contacts = [(n, loss) for n in notes for loss in clip.discrete_losses
                    if n.clear and n.outcome == 'hit' and n.windup in frames and n.contact in frames
                    and n.contact not in used and n.windup < n.contact
                    and frames[n.windup].segment == frames[frame].segment == frames[n.contact].segment
                    and abs(frames[n.contact].ms-loss.at_ms) <= 65
                    and frames[n.windup].ms-120 <= f.ms < loss.at_ms <= f.contact_ms+120]
        if len(contacts) != 1:
            row['finding'] = 'ambiguous_or_no_hit'
            continue
        note, loss = contacts[0]
        used.add(note.contact)
        if assisted(clip, min(f.ms, press), loss.at_ms+150):
            row['finding'] = 'shared_or_incomplete'
            continue
        same = note.move == f.move
        row.update(finding='same_move' if same else 'identity_unconfirmed', observed_name=note.name,
                   predicted_ms=f.contact_ms, drop_ms=loss.at_ms, lead_before_drop_ms=loss.at_ms-press,
                   drop_minus_prediction_ms=loss.at_ms-f.contact_ms)
        # This is a timing exposure, not a completed action or an outcome label.
        move = moves[f.move]
        move.exposures = (move.exposures+[Exposure(
            source=digest, control=event['control'], companion=event.get('companion'), hold_ms=event['hold_ms'], requested_ms=event['lead_ms'],
            actual_ms=loss.at_ms-press, same_move=same, complete=event['state'] == 'finished')])[-16:]
    return reports
