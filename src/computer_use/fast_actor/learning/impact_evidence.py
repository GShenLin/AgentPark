"""Correlate intervention edges with one measured resource drop, never a guessed attack name."""
from uuid import uuid4

from ...realtime.impact import ImpactEvidence, ResponseWindow
from .attribution import shared_window


def capture_intervention(episode, sample, guard):
    """Called at confirmation while the writer is locked. Do not decode or store frames here."""
    loss = sample.loss
    at = loss.at_ms
    start = max(at-2300, next((s.ms for s in episode.frames if s.segment == sample.segment), at))
    previous = next((s.loss for s in reversed(episode.frames)
                     if s.segment == sample.segment and s.loss and s.loss.decline_from is None
                     and s.loss.at_ms < at), None)
    if previous:
        start = max(start, previous.at_ms+1)
    result = dict(key=uuid4().hex, before=loss.before, after=loss.after,
                  gap_ms=at-previous.at_ms if previous else None,
                  reaction_ms=max(0, round(episode.ages[-1])) if episode.ages else 0)
    if guard is None:
        return ImpactEvidence(response=None, **result)
    window = ResponseWindow(control=guard.control, companion=guard.companion, hold_ms=guard.hold_ms,
                            earliest_ms=guard.earliest_ms, latest_ms=guard.latest_ms)
    edges = []
    for edge in reversed(episode.edges):
        if edge.ms < start:
            break
        if edge.ms <= loss.confirmed_ms and edge.key != 'move_relative':
            edges.append(edge)
    edges.reverse()
    presses = [e for e in edges if e.key == window.control and e.down and not e.transferred]
    down = presses[-1] if presses else None
    if down:
        start_press = end_press = down.ms
        if window.companion:
            partners = [e for e in edges if e.down and e.key == window.companion and not e.transferred
                        and e.policy == down.policy and e.prediction_frame == down.prediction_frame]
            partner = min(partners, key=lambda e: abs(e.ms-down.ms), default=None)
            if partner:
                start_press, end_press = sorted((down.ms, partner.ms))
            if not partner or any(e.key in guard.controls and not e.down
                                  and start_press <= e.ms < end_press for e in edges):
                result['missing_companion'] = True
        result['press_lead_ms'] = at-end_press
        release = next((e.ms for e in edges if e.key in guard.controls and not e.down
                        and e.ms >= end_press), None)
        if release is not None:
            result['release_lead_ms'] = at-release
        result['overlap'] = any(e.transferred or (e.key not in guard.controls and e.down)
                                for e in edges if e.ms >= start_press)
        event = next((e for e in reversed(episode.short.history) if e.get('reason') == 'timed_guard'
                      and e['frame'] == down.prediction_frame and e['policy'] == down.policy
                      and e['control'] == window.control and e.get('companion') == window.companion), None)
        if event:
            result.update(predicted_move=event['move'], predicted_frame=event['frame'],
                          parent_key=event.get('impact_key'),
                          predicted_error_ms=at-event['predicted_ms'], previous_request_ms=event['lead_ms'])
    if episode.player_trace:
        since = down.ms if down else start
        trace = episode.player_trace.window(since, loss.confirmed_ms, limit=80)
        result['overlap'] = result.get('overlap', False) or shared_window(trace, since, loss.confirmed_ms)
    return ImpactEvidence(response=window, **result)
