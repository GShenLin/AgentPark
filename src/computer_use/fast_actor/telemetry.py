"""Six-clock latency accounting and percentile summaries for desktop control turns."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class TurnClocks:
    """Decomposed per-turn latency clocks (milliseconds)."""

    observation_ms: int = 0
    transport_ms: int | None = None
    ttfa_ms: int | None = None
    inference_ms: int | None = None
    dispatch_ms: int | None = None
    feedback_ms: int | None = None
    transport_kind: str | None = None

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {'observation_ms': self.observation_ms}
        for key in ('transport_ms', 'ttfa_ms', 'inference_ms', 'dispatch_ms', 'feedback_ms', 'transport_kind'):
            value = getattr(self, key)
            if value is not None:
                data[key] = value
        return data


def _percentile(values: list[int], pct: float) -> int:
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    pos = (len(ordered) - 1) * pct
    lo = int(pos)
    hi = min(lo + 1, len(ordered) - 1)
    frac = pos - lo
    return round(ordered[lo] + (ordered[hi] - ordered[lo]) * frac)


def _metric_summary(values: list[int]) -> dict[str, int]:
    return {
        'median_ms': _percentile(values, 0.50),
        'p95_ms': _percentile(values, 0.95),
        'max_ms': max(values),
    }


def summarize_timings(turn_timings: list[Any]) -> dict[str, Any]:
    """Compute compact median/p95/max summaries across turns and live reviews."""
    summary: dict[str, Any] = {'turns': len(turn_timings)}
    if not turn_timings:
        return summary

    decision_ms = [int(t.decision_ms) for t in turn_timings if t.decision_ms > 0]
    execute_ms = [int(t.execute_ms) for t in turn_timings if t.execute_ms > 0]
    observation_ms = [int(t.observation_ms) for t in turn_timings if t.observation_ms > 0]
    if decision_ms:
        summary['decision'] = _metric_summary(decision_ms)
    if execute_ms:
        summary['execute'] = _metric_summary(execute_ms)
    if observation_ms:
        summary['observation'] = _metric_summary(observation_ms)

    clock_buckets: dict[str, list[int]] = {
        'transport_ms': [],
        'ttfa_ms': [],
        'inference_ms': [],
        'dispatch_ms': [],
        'feedback_ms': [],
    }
    transports: list[str] = []
    live_reviews: list[int] = []
    for timing in turn_timings:
        clocks = getattr(timing, 'clocks', None)
        if isinstance(clocks, dict):
            for key, bucket in clock_buckets.items():
                val = clocks.get(key)
                if isinstance(val, (int, float)) and val >= 0:
                    bucket.append(int(round(val)))
            kind = clocks.get('transport_kind')
            if isinstance(kind, str) and kind and kind not in transports:
                transports.append(kind)
        reflex = getattr(timing, 'reflex', None)
        if isinstance(reflex, dict):
            review_ms = reflex.get('review_ms')
            if isinstance(review_ms, list):
                live_reviews.extend(int(v) for v in review_ms if isinstance(v, (int, float)) and v >= 0)

    for key, bucket in clock_buckets.items():
        if bucket:
            summary[key[:-3]] = _metric_summary(bucket)
    if transports:
        summary['transport_kinds'] = transports
    if live_reviews:
        summary['live_review'] = _metric_summary(live_reviews)
    return summary
