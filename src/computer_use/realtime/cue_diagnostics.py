"""Per-cue live self-observability for the reflex system.

Tracks why each armed ColorCue did or did not trigger (gating, near-miss peak
signal vs threshold, triggers, and scheduler skips) with negligible per-frame
overhead so both the live Actor and mid-fight analysis engine can diagnose and
tune reflex hooks without waiting for defeat.
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass
class CueCounters:
    frames: int = 0
    gated_gauge: int = 0
    gated_requires: int = 0
    peak_value: float = 0.0
    min_value: float | None = None
    peak_delta: float = 0.0
    near_misses: int = 0
    triggers: int = 0
    last_value: float | None = None
    spam_dampings: int = 0
    auto_raised_threshold: float | None = None

    def record_gated(self, *, gauge: bool, requires: bool) -> None:
        self.frames += 1
        if gauge:
            self.gated_gauge += 1
        elif requires:
            self.gated_requires += 1

    def record_sample(self, *, fraction: float, delta: float | None, threshold: float,
                      triggered: bool, is_below: bool) -> None:
        self.frames += 1
        self.last_value = fraction
        if fraction > self.peak_value:
            self.peak_value = fraction
        if self.min_value is None or fraction < self.min_value:
            self.min_value = fraction
        if delta is not None and delta > self.peak_delta:
            self.peak_delta = delta
        if triggered:
            self.triggers += 1
        elif is_below:
            # Near-miss for a left_bar below threshold: dipped within +0.10 of threshold without firing.
            if fraction > 0.0 and threshold <= fraction <= threshold + 0.10:
                self.near_misses += 1
        elif delta is not None and threshold > 0.0 and 0.5 * threshold <= delta < threshold:
            self.near_misses += 1


class CueDiagnostics:
    """Mutable per-policy counters owned exclusively by the capture thread."""

    def __init__(self, count: int) -> None:
        self.items = [CueCounters() for _ in range(count)]

    def snapshot(self, cues) -> tuple[dict, ...]:
        rows: list[dict] = []
        for idx, (cue, stat) in enumerate(zip(cues, self.items)):
            kind = 'below' if cue.below is not None else 'rise' if cue.rise is not None else 'fall'
            threshold = cue.below if cue.below is not None else (cue.rise if cue.rise is not None else cue.fall)
            row: dict = {
                'index': idx,
                'hue': cue.hue,
                'pattern': cue.pattern,
                'edge': kind,
                'threshold': threshold,
                'control': cue.control,
                'region': [cue.region.x, cue.region.y, cue.region.width, cue.region.height],
                'during_gauge': cue.during_gauge,
                'frames': stat.frames,
                'triggers': stat.triggers,
            }
            if stat.gated_gauge:
                row['gated_gauge'] = stat.gated_gauge
            if stat.gated_requires:
                row['gated_requires'] = stat.gated_requires
            if kind == 'below':
                if stat.min_value is not None:
                    row['min_value'] = round(stat.min_value, 4)
            else:
                row['peak_value'] = round(stat.peak_value, 4)
                row['peak_delta'] = round(stat.peak_delta, 4)
            if stat.last_value is not None:
                row['last_value'] = round(stat.last_value, 4)
            if stat.near_misses:
                row['near_misses'] = stat.near_misses
            if stat.spam_dampings:
                row['spam_dampings'] = stat.spam_dampings
                row['auto_raised_threshold'] = stat.auto_raised_threshold
                row['noisy_spam'] = True
            rows.append(row)
        return tuple(rows)


def merge_dispatch_skips(diagnostics: tuple[dict, ...], cue_events: list[dict], policy: int) -> list[dict]:
    """Combine capture-side signal diagnostics with writer-side dispatch outcomes for a policy."""
    if not diagnostics:
        return []
    by_idx: dict[int, dict[str, int]] = {}
    frame_to_idx: dict[int, int] = {}
    preempted_counts: dict[int, int] = {}
    for ev in cue_events:
        if ev.get('policy') != policy:
            continue
        idx = ev.get('cue_index')
        if idx is None:
            continue
        bucket = by_idx.setdefault(idx, {'fired': 0, 'cooldown': 0, 'lower_priority': 0, 'unavailable': 0})
        if ev.get('triggered'):
            bucket['fired'] += 1
            if ev.get('frame') is not None:
                frame_to_idx[ev['frame']] = idx
        else:
            state = ev.get('state')
            if state == 'cooldown':
                bucket['cooldown'] += 1
            elif state == 'lower_priority':
                bucket['lower_priority'] += 1
                blocker_frame = ev.get('blocked_by_frame')
                blocker_idx = frame_to_idx.get(blocker_frame)
                if blocker_idx is not None:
                    preempted_counts[blocker_idx] = preempted_counts.get(blocker_idx, 0) + 1
            elif state == 'learned_unavailable':
                bucket['unavailable'] += 1
    merged: list[dict] = []
    for row in diagnostics:
        out = dict(row)
        counts = by_idx.get(row['index'])
        if counts:
            out['dispatched'] = counts['fired']
            for key in ('cooldown', 'lower_priority', 'unavailable'):
                if counts[key]:
                    out[f'blocked_{key}'] = counts[key]
        preempted = preempted_counts.get(row['index'], 0)
        if preempted:
            out['preempted_others'] = preempted
        frames = int(out.get('frames', 0))
        triggers = int(out.get('triggers', 0))
        if out.get('edge') in ('rise', 'fall') and frames >= 60 and triggers >= 6:
            cd_skips = int(out.get('blocked_cooldown', 0))
            if cd_skips >= 4 or preempted >= 2 or (triggers / (frames / 60.0)) >= 0.45:
                out['noisy_spam'] = True
        merged.append(out)
    return merged
