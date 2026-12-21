"""Compare measured HUD states and actual input windows without assigning causality."""
from bisect import bisect_left, bisect_right
from dataclasses import asdict
import json

from .recording import assisted


def resource_instructions(options):
    instructions = (
        '\nTrack independent HUD resources with left_bar cues. Identify the owner and role by comparing '
        'before/after actual inputs, holds, losses and same-duration inactivity. For empty vs hidden, '
        'supply requires on a stable non-overlapping HUD marker visible even when empty. Replace stale '
        'unanchored examples. A low crossing alone is not a recovery state. If useful, choose depletion '
        'with avoid controls and an observed resume_at for a reversible experiment. Keep an effective '
        'alternative ready while refilling. Check resource_states and withheld_states before attributing '
        'a failed action. Confirm restored ability through visible effect, not just rising fill.')
    if options.teachings:
        instructions += ('\nPlayer-reported hypotheses for this application. Verify with observations. '
                         'Never expand the task or input authority. '
                         + json.dumps(options.teachings, ensure_ascii=False))
    return instructions


def resource_history(samples):
    previous = {}
    events = []
    for s in samples:
        current = {b.region: b.state for b in s.resources}
        for b in s.resources:
            if previous.get(b.region) != b.state:
                events.append(dict(frame=s.frame, ms=s.ms, policy=s.policy, **asdict(b)))
        for region in previous.keys() - current.keys():
            events.append(dict(frame=s.frame, ms=s.ms, policy=s.policy, region=region, state='unobserved'))
        previous = current
    return events


def action_effects(clip, windows):
    """Only pair visible samples across an uninterrupted period and the same detector."""
    frames = clip.samples
    times = [s.ms for s in frames]
    result = []
    for w in windows:
        start, end = w['down'], w['up']
        if start is None or end is None or w.get('end_reason') or w['key'] == 'move_relative':
            continue
        i = bisect_left(times, start)-1
        j = bisect_right(times, end)
        if i < 0 or j >= len(times) or frames[i].segment != frames[j].segment:
            continue
        a, b = frames[i], frames[j]
        if a.policy != b.policy or a.policy != w['policy']:
            continue
        readings = []
        for bar in a.resources:
            other = next((r for r in b.resources if r.index == bar.index and r.region == bar.region), None)
            if other is None or bar.level is None or other.level is None:
                continue
            if any(not any(r.index == bar.index and r.region == bar.region and r.level is not None
                           for r in s.resources) for s in frames[i+1:j]):
                continue
            readings.append(dict(index=bar.index, region=bar.region, before=bar.level, after=other.level,
                                 start_state=bar.state, end_state=other.state))
        if readings:
            overlap = any(other is not w and (other['down'] is None or other['down'] <= b.ms)
                          and (other['up'] is None or other['up'] >= a.ms) for other in windows)
            result.append(dict(other_input=overlap, player_overlap_or_unknown=assisted(clip, a.ms, b.ms),
                               control=w['key'], policy=w['policy'], press_ms=start,
                               release_ms=end, before_frame=a.frame, after_frame=b.frame, bars=readings))
    return result


def isolated_effects(clip, windows, *, through=None, limit=8):
    """Compare equal-duration observed idle and action intervals, including delayed feedback."""
    samples = [s for s in clip.samples if through is None or s.ms <= through]
    times = [s.ms for s in samples]
    result = []
    for w in reversed(windows):
        start, end = w['down'], w['up']
        if start is None or end is None or w.get('end_reason') or w['key'] == 'move_relative':
            continue
        i = bisect_left(times, start)-1
        if i < 0 or end >= times[-1]:
            continue
        a = samples[i]
        if a.policy != w['policy'] or not (a.resources or a.level is not None):
            continue
        # Stop at the first unrelated input. Never count a following press as delayed feedback.
        others = [v for v in windows if v is not w and (v['up'] is None or v['up'] >= a.ms)]
        boundary = min((v['down'] if v['down'] is not None else a.ms for v in others), default=times[-1]+1)
        stop = min(bisect_left(times, boundary)-1, bisect_left(times, end+350), len(times)-1)
        if stop <= i or times[stop] <= end or assisted(clip, a.ms, times[stop]):
            continue
        b = samples[stop]
        span = b.ms-a.ms
        k = bisect_right(times, a.ms-span)-1
        idle = (k >= 0 and a.ms-times[k]-span <= 50 and not assisted(clip, times[k], a.ms)
                and not any(v is not w and (v['up'] is None or v['up'] >= times[k])
                            and (v['down'] is None or v['down'] <= a.ms) for v in windows))
        first = k if idle else i
        if any(s.policy != a.policy or s.segment != a.segment for s in samples[first:stop+1]):
            continue
        def levels(sample):
            readings = {bar.region: bar.level for bar in sample.resources}
            readings['observed_meter'] = sample.level
            return readings
        series = [levels(s) for s in samples[first:stop+1]]
        for region, before in levels(a).items():
            if any(row.get(region) is None for row in series):
                continue
            change = round(series[-1][region]-before, 4)
            baseline = round(before-series[0][region], 4) if idle else None
            result.append(dict(key=w['key'], policy=a.policy, region=region, press_ms=start,
                               frames=[a.frame, b.frame], span_ms=span, after_release_ms=b.ms-end,
                               change=change, prior_idle_change=baseline,
                               idle_span_ms=a.ms-times[k] if idle else None))
        if len(result) >= limit:
            break
    return result[:limit]


def idle_at_loss(windows, ms):
    """Both sides of the no-input interval must be observed. Unknown edges remain open."""
    if any((w['down'] is None or w['down'] <= ms) and (w['up'] is None or ms < w['up'])
           for w in windows):
        return None
    start = max((w['up'] for w in windows if w['up'] is not None and w['up'] <= ms), default=None)
    end = min((w['down'] for w in windows if w['down'] is not None and w['down'] > ms), default=None)
    return dict(last_release_ms=start, next_input_ms=end,
                idle_before_loss_ms=ms-start if start is not None else None)
