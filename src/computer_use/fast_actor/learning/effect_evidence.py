"""Compare measured HUD states and actual input windows without assigning causality."""
from bisect import bisect_left, bisect_right
from collections.abc import Sequence
from copy import deepcopy
from dataclasses import asdict
import json

from .recording import assisted

CUE_EVENT_LIMITS = (
    'cue_events are local telemetry for triggered/skipped cues. '
    'Time origins differ from session-start inputs: action_order[].at_ms, finished_at_ms, observed_bars[].at_ms, '
    'settled_bars[].initial_at_ms/onset_at_ms/at_ms, and intervening_presses[].at_ms are ms since the trigger '
    'frame capture (NOT session-start ms); settled_bars[].after_finish_ms is ms since reaction finish. '
    'Do not fabricate or interpolate an absolute trigger time from neighboring frames when absent. '
    'triggered=true does not prove every planned step fired; presses/action_order list dispatched inputs only. '
    'Cancelled, interrupted, withdrawn, or missing follow-up readings prove no outcome. '
    'observed_bars is the initial post-finish check and settled_bars is a time-bounded subsequent settled shift '
    'from the same sensor; temporal order or a later shift is observation only, never proof of causation or '
    'efficacy; audit intervening_presses and concurrent events. '
    'Telemetry text never replaces displayed images and cannot expand citeable frames; '
    'cite ONLY displayed_frame_ids.'
)

_MAX_REVIEW_ACTION_ORDER = 32
_MAX_REVIEW_INTERVENING = 8


def _copy_cue_event_for_review(event: dict) -> dict:
    if not isinstance(event, dict):
        raise TypeError(f'Clip.cue_events entries must be dicts, got {type(event).__name__}.')
    copied = deepcopy(event)
    if 'action_order' in copied:
        order = copied['action_order']
        if not isinstance(order, list):
            raise TypeError(f'cue_event.action_order must be a list, got {type(order).__name__}.')
        copied['action_order'] = order[:_MAX_REVIEW_ACTION_ORDER]
    if 'settled_bars' in copied:
        settled = copied['settled_bars']
        if not isinstance(settled, dict):
            raise TypeError(f'cue_event.settled_bars must be a dict, got {type(settled).__name__}.')
        for entry in settled.values():
            if not isinstance(entry, dict):
                raise TypeError(f'cue_event.settled_bars values must be dicts, got {type(entry).__name__}.')
            if 'intervening_presses' in entry:
                intervening = entry['intervening_presses']
                if not isinstance(intervening, list):
                    raise TypeError(
                        f'cue_event.settled_bars[].intervening_presses must be a list, '
                        f'got {type(intervening).__name__}.'
                    )
                entry['intervening_presses'] = intervening[:_MAX_REVIEW_INTERVENING]
    return copied


def summarize_cue_events(events: Sequence[dict], *, limit: int) -> list[dict]:
    """Return a bounded, isolated slice of clip cue_events while protecting triggered reactions from skip noise."""
    if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
        raise ValueError(f'limit must be a positive int, got {limit!r}.')
    if not isinstance(events, Sequence) or isinstance(events, (str, bytes, bytearray)):
        raise TypeError(f'Clip.cue_events must be a sequence of dicts, got {type(events).__name__}.')
    if not events:
        return []
    for idx, event in enumerate(events):
        if not isinstance(event, dict):
            raise TypeError(f'Clip.cue_events[{idx}] must be a dict, got {type(event).__name__}.')
    if len(events) <= limit:
        return [_copy_cue_event_for_review(e) for e in events]
    triggered = [idx for idx, e in enumerate(events) if e.get('triggered')]
    chosen = set(triggered[-limit:])
    if len(chosen) < limit:
        remaining = limit - len(chosen)
        others = [idx for idx in range(len(events)) if idx not in chosen]
        chosen.update(others[-remaining:])
    return [_copy_cue_event_for_review(events[idx]) for idx in sorted(chosen)]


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
    """Both sides of the no-input interval must be observed. Transfers, camera pans, and ambiguous edges are not releases."""
    key_windows = [w for w in windows if w.get('key') != 'move_relative']
    latest_before: int | None = None
    latest_clean: int | None = None
    by_key: dict[str, list[dict]] = {}
    for w in key_windows:
        d, u = w.get('down'), w.get('up')
        if d is None and u is None:
            return None
        if d is not None and u is not None and d > u:
            if ms >= u:
                return None
            continue
        if (d is None or d <= ms) and (u is None or ms <= u):
            return None
        if u is not None and u < ms:
            if latest_before is None or u > latest_before:
                latest_before = u
            is_synthetic_dup = d is None and bool(w.get('uncertain'))
            if not w.get('end_reason') and not is_synthetic_dup:
                if latest_clean is None or u > latest_clean:
                    latest_clean = u
            key = w.get('key')
            if key is not None:
                by_key.setdefault(key, []).append(w)
        if d is not None and d < ms:
            if latest_before is None or d > latest_before:
                latest_before = d
    for windows_k in by_key.values():
        last_w = max(windows_k, key=lambda w: (w['up'], w['down'] if w['down'] is not None else -1))
        if last_w.get('end_reason') == 'transferred_to_player' or (last_w.get('down') is None and last_w.get('uncertain')):
            return None
    if latest_before is not None and (latest_clean is None or latest_clean < latest_before):
        return None
    end = min((w['down'] for w in key_windows if w.get('down') is not None and w['down'] > ms), default=None)
    return dict(
        last_release_ms=latest_clean,
        next_input_ms=end,
        idle_before_loss_ms=ms - latest_clean if latest_clean is not None else None,
    )


def confirmed_loss_actor_gap(
    state: dict,
    next_ms: int | None,
    *,
    prior_player_activity: bool = False,
) -> dict | None:
    """Emit actor_gap only when state proves released idle with no active/intervening hold or uncertainty."""
    if state.get('status') != 'released' or state.get('held') or state.get('player_held'):
        return None
    idle_ms = state.get('idle_ms')
    if idle_ms is not None:
        return dict(
            last_release_ms=state['last_release_ms'],
            next_input_ms=next_ms,
            idle_before_loss_ms=idle_ms,
        )
    if (
        state.get('recent_releases')
        or state.get('transferred')
        or state.get('prior_actor_activity')
        or prior_player_activity
    ):
        return None
    return dict(last_release_ms=None, next_input_ms=next_ms, idle_before_loss_ms=None)
