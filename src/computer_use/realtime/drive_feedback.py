"""Accumulate actual device input between two visual decisions."""
from __future__ import annotations

from collections import Counter, deque
from dataclasses import asdict
from statistics import median
from time import perf_counter

from .action_space import LIVE_MOVEMENT_KEYS
from .color_cues import HoldCondition
from .motion_evidence import MovementSample


class HoldHistory:
    """Last actual press as of the image time. Never inspect planned input."""

    def __init__(self):
        self._intervals: dict[str, deque[tuple[float, float | None]]] = {}

    def clear(self) -> None:
        self._intervals.clear()

    def record(self, key: str, down: bool, now: float) -> None:
        spans = self._intervals.setdefault(key, deque(maxlen=32))
        if down:
            spans.append((now, None))
        elif spans and spans[-1][1] is None:
            spans[-1] = (spans[-1][0], now)

    def match(self, condition: HoldCondition, captured: float) -> dict | None:
        for start, release in reversed(self._intervals.get(condition.control, ())):
            if start > captured:
                continue
            released = release is not None and release <= captured
            end = release if released else captured
            if end < start + condition.min_ms / 1000:
                return None
            if released and (not condition.released_within_ms or captured > end + condition.released_within_ms / 1000):
                return None
            return dict(control=condition.control, held_ms=round((end-start)*1000),
                        released_ms=round((captured-end)*1000) if released else None)
        return None


class ReactionEvidence:
    """Pair visible bar readings around one completed response. No progress credit."""

    def __init__(self):
        self.event = None
        self.bars = {}

    def clear(self):
        self.event = None
        self.bars.clear()

    def begin(self, event, cues, signal):
        self.clear()
        self.event = event
        self.started = signal.captured
        self.bars = {i: (cues[i], level, []) for i, level in signal.match.cue_levels if level > 0 or cues[i].anchored}

    def observe(self, cues, signal):
        event = self.event
        if not event or event['state'] in ('active', 'suspended'):
            return
        if event['state'] != 'finished' or not event['presses']:
            self.clear()
            return
        # A removed or hidden sensor is inconclusive. Never pair observations
        # across a different bar, interruption, or subsequent reflex.
        levels = dict(signal.match.cue_levels)
        for index, (bar, before, samples) in tuple(self.bars.items()):
            level = levels.get(index)
            if level is None or (level == 0 and not bar.anchored) or index >= len(cues) or cues[index] != bar:
                del self.bars[index]
                continue
            samples.append(level)
            if len(samples) >= bar.confirmations:
                event.setdefault('observed_bars', {})[index] = dict(
                    before=before, after=median(samples), at_ms=round((signal.captured-self.started)*1000))
                del self.bars[index]
        if not self.bars:
            self.clear()


class DriveFeedback:
    def __init__(self, clock=perf_counter):
        self.clock = clock
        self.tracker_ms = 0.
        self.tracker_count = self.stuck_events = 0
        self.movement = LIVE_MOVEMENT_KEYS
        self._moving: dict[str, float] = {}
        self._spans: list[tuple[str, float, float]] = []
        self.controls: set[str] = set()
        self.dx = self.dy = 0
        self.presses: Counter[str] = Counter()
        self.motion_history: deque[dict] = deque(maxlen=128)
        self._motion: deque[MovementSample] = deque(maxlen=16)
        self.interruptions: deque[dict] = deque(maxlen=32)
        self.interruption = None

    def track(self, match):
        if match.tracker_ms > 0.:
            self.tracker_ms += match.tracker_ms
            self.tracker_count += 1
        if match.stuck:
            self.stuck_events += 1

    def observe_motion(self, generation: int, seq: int, sample: MovementSample):
        self._motion.append(sample)
        self.motion_history.append(dict(policy=generation, frame=seq, **asdict(sample)))

    def interrupt(self, generation, reason, chunks, held):
        self._motion.clear()
        planned = set()
        for state in (chunks.base, chunks.reflex):
            if state:
                planned.update(state.chunk.controls_used())
        self.interruption = dict(policy=generation, reason=reason, presses=dict(self.presses),
                                 released=sorted(held), no_new_press=sorted(planned - self.presses.keys()))
        self.interruptions.append(self.interruption)

    def record(self, key, down, dx, dy):
        self.dx += dx
        self.dy += dy
        # A release after the previous review is also evidence that a control
        # was active during this interval, even if the next review sees no hold.
        if key:
            self.controls.add(key)
            if down:
                self.presses[key] += 1
                if key in self.movement:
                    self._moving[key] = self.clock()
            elif key in self._moving:
                self._spans.append((key, self._moving.pop(key), self.clock()))
        if dx or dy:
            self.controls.add('move_relative')

    def take(self, held: set[str]) -> dict:
        controls = self.controls | held
        result = dict(dispatched=sorted(controls), relative_counts=(self.dx, self.dy))
        if self._moving or self._spans:
            # Clip a continuous hold at each observation, then count only its remainder.
            now = self.clock()
            spans = self._spans + [(key, start, now) for key, start in self._moving.items()]
            spans.sort(key=lambda item: item[1])
            origin = spans[0][1]
            result['movement_ms'] = [(key, round((start-origin)*1000), round((end-start)*1000))
                                     for key, start, end in spans]
            self._moving = {key: now for key in self._moving if key in held}
            self._spans.clear()
        if self._motion:
            result['feature_motion'] = dict(
                width_px=256, measured_ms=sum(m.span_ms for m in self._motion),
                median_px_per_sample=round(median(m.median_px for m in self._motion), 2),
                latest=asdict(self._motion[-1]))
            self._motion.clear()
        if self.interruption:
            result['interrupted_policy'] = self.interruption
            self.interruption = None
        self.controls.clear()
        self.dx = self.dy = 0
        return result
