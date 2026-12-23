"""Actual agent press windows, independent of visual sampling."""
from collections import Counter, defaultdict
from statistics import median

from .guard_evidence import (
    MAX_GUARD_RETIREMENTS,
    summarize_guard_lifecycle,
    trial_primary_press_count,
)
from ...realtime.horizon_contracts import trial_primary_pressed
from .recording_types import Clip


def _pair(clip: Clip):
    duplicate = set()
    starts, result, turns = {}, [], {}
    for edge in clip.inputs:
        if edge.key == 'move_relative':
            key = (edge.policy, edge.ms//500)
            pan = turns.setdefault(key, [edge.ms, edge.ms, 0, 0])
            pan[1] = edge.ms
            pan[2] += edge.dx
            pan[3] += edge.dy
        elif edge.down:
            if edge.key in starts:
                duplicate.add(id(starts[edge.key]))
                duplicate.add(id(edge))
                prior = starts[edge.key]
                result.append(dict(key=edge.key, down=prior.ms, up=edge.ms, policy=prior.policy,
                                   uncertain=True, origin=prior.origin))
            starts[edge.key] = edge
        else:
            first = starts.pop(edge.key, None)
            result.append(dict(key=edge.key, down=first.ms if first else None, up=edge.ms,
                               policy=first.policy if first else edge.policy,
                               uncertain=id(first) in duplicate, origin=first.origin if first else None))
            if edge.transferred:
                result[-1]['end_reason'] = 'transferred_to_player'
    for key, first in starts.items():
        result.append(dict(key=key, down=first.ms, up=None, policy=first.policy, origin=first.origin))
    for (policy, _), (start, end, dx, dy) in turns.items():
        result.append(dict(key='move_relative', down=start, up=end, policy=policy, dx=dx, dy=dy))
    return sorted(result, key=lambda e: e['down'] if e['down'] is not None else -1)


def _public(windows):
    return [{k: v for k, v in w.items() if k not in ('uncertain', 'origin')} for w in windows]


def input_windows(clip: Clip) -> list[dict]:
    return _public(_pair(clip))


def _player_reason(data, start, end):
    if not data:
        return None
    if data['incomplete'] or data.get('from_ms', start) > start or data['through_ms'] < end:
        return 'player_incomplete'
    motion = data.get('pointer_motion_ms')
    if motion and motion[0] < end and motion[1] >= start:
        return 'player_overlap'
    for action in data['actions']:
        at = action['at_ms']
        if at < end and at + max(1, action['duration_ms']) > start:
            return 'player_overlap'
    return None


def audit_windows(clip: Clip, controls=None):
    windows = _pair(clip)
    reasons = {'inputs_truncated'} if clip.inputs_truncated else set()
    if clip.player_actions and (clip.player_actions['incomplete'] or (clip.samples and (
            clip.player_actions.get('from_ms', clip.samples[0].ms) > clip.samples[0].ms
            or clip.player_actions['through_ms'] < clip.samples[-1].ms))):
        reasons.add('player_incomplete')
    counts = defaultdict(Counter)
    partners = defaultdict(Counter)
    origins = defaultdict(Counter)
    active = []
    for w in windows:
        key = w['key']
        if key == 'move_relative':
            continue
        start, end = w['down'], w['up']
        if w.get('origin'):
            origins[key][w['origin']] += 1
        issues = set()
        if start is None:
            issues.add('missing_down')
            start = -1
        if end is None:
            issues.add('missing_up')
            end = float('inf')
        if w.get('uncertain'):
            issues.add('duplicate_down')
        if end <= start:
            issues.add('ambiguous_duration')
        if w.get('end_reason'):
            issues.add(w['end_reason'])
        player = _player_reason(clip.player_actions, start, end)
        if player:
            issues.add(player)
        reasons.update(issues)
        seen = set()
        # Windows are ordered by onset. Count each distinct partner once per press.
        active = [item for item in active if item[1] > start]
        for other, stop, prior in active:
            if other != key and start < min(end, stop):
                prior.add(key)
                seen.add(other)
        active.append((key, end, seen))
        w['partners'] = seen
        w['uncertain'] = bool(issues)

    for w in windows:
        if 'partners' not in w:
            continue
        seen = w.pop('partners')
        key = w['key']
        counts[key]['unknown' if w['uncertain'] else 'overlapped' if seen else 'isolated'] += 1
        partners[key].update(seen)
    rows = {}
    for key, c in sorted(counts.items()):
        known = c['isolated'] + c['overlapped']
        top = sorted(partners[key].items(), key=lambda pair: (-pair[1], pair[0]))[:2]
        rows[key] = [c['isolated'], c['overlapped'], c['unknown'],
                     round(100*c['isolated']/known, 1) if known else None, [list(t) for t in top]]
    audit = dict(scope='clip', complete=not reasons, rows=rows,
                 cols=['isolated', 'overlapped', 'unknown', 'iso_pct', 'partners'],
                 camera_moves=sum(e.key == 'move_relative' for e in clip.inputs))
    if origins:
        audit['origins'] = {k: dict(v) for k, v in origins.items()}
    if reasons:
        audit['incomplete_reasons'] = sorted(reasons)
    elif controls is not None:
        audit['not_executed'] = sorted(set(controls) - rows.keys() - {'move_relative'})
    return _public(windows), audit


def guard_coverage(clip: Clip, windows, guard_controls=(), *, max_retirements: int = MAX_GUARD_RETIREMENTS):
    """A held primary control is evidence of input, never proof of a successful defense."""
    offers = clip.opportunities
    trials = [t for t in clip.trials if t.get('reason') == 'timed_guard']
    guards = set(guard_controls)
    for event in (*offers, *trials):
        if event.get('control'):
            guards.add(event['control'])
        guards.update(event.get('guard_controls', ()))
    leads = [e['lead_ms'] for e in offers if e.get('lead_ms') is not None]
    if not leads:
        leads = [t['lead_ms'] for t in trials if t.get('lead_ms') is not None]
    press_counts = [trial_primary_press_count(trial) for trial in trials]
    losses = Counter(held=0, absent=0, unknown=0)
    intervals = [w for w in windows if w['key'] in guards]
    for loss in clip.discrete_losses:
        active = [w for w in intervals if (w['down'] is None or w['down'] <= loss.at_ms)
                  and (w['up'] is None or loss.at_ms < w['up'])]
        if any(w['down'] is not None for w in active):
            losses['held'] += 1
        elif active or not guards or clip.inputs_truncated:
            losses['unknown'] += 1
        else:
            losses['absent'] += 1
    result = dict(opportunity_status=dict(Counter(o['status'] for o in offers)),
                  plan_sources=dict(Counter(o['plan_source'] for o in offers)),
                  timed_guard_presses=sum(press_counts),
                  trials_with_press=sum(trial_primary_pressed(trial) for trial in trials),
                  discrete_losses=dict(losses))
    if leads:
        result['lead_ms'] = dict(min=min(leads), median=median(leads), max=max(leads))
    result.update(summarize_guard_lifecycle(offers, trials, max_retirements=max_retirements))
    return result
