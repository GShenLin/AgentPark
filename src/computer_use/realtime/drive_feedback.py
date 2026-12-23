"""Accumulate actual device input between two visual decisions."""
from __future__ import annotations

from collections import Counter, deque
from dataclasses import asdict, dataclass, field
from statistics import median
from time import perf_counter

from .action_space import LIVE_MOVEMENT_KEYS
from .color_cues import HoldCondition
from .motion_evidence import MovementSample

SETTLED_WINDOW_SEC = 1.5
SETTLED_MIN_DELTA = 0.02
SETTLED_BAND = 0.02
MAX_OBSERVATION_GAP_SEC = 0.5
MAX_ACTION_ORDER = 32
MAX_INTERVENING_INPUTS = 8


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


@dataclass
class _FollowupBar:
    bar: object
    before: float
    initial_after: float
    initial_at_ms: int
    initial_frame: int | None
    anchor: float | None = None
    onset_at_ms: int | None = None
    onset_frame: int | None = None
    run: list[float] = field(default_factory=list)

    def reset_run(self) -> None:
        self.anchor = None
        self.onset_at_ms = None
        self.onset_frame = None
        self.run.clear()


def _bar_source(index: int, bar) -> dict:
    region = bar.region
    return dict(
        cue_index=index,
        region=(region.x, region.y, region.width, region.height),
        hue=bar.hue,
        pattern=bar.pattern,
    )


class ReactionEvidence:
    """Pair visible bar readings around one completed response. No progress credit."""

    def __init__(self, *, settled_window_sec: float = SETTLED_WINDOW_SEC,
                 max_gap_sec: float = MAX_OBSERVATION_GAP_SEC):
        self.settled_window_sec = settled_window_sec
        self.max_gap_sec = max_gap_sec
        self.event = None
        self.started = 0.0
        self.revision = None
        self.reflex_triggers: int | None = None
        self.last_captured: float | None = None
        self.finished_at: float | None = None
        self.bars: dict[int, tuple] = {}
        self.followup: dict[int, _FollowupBar] = {}
        self.action_order: list[dict] = []
        self.intervening: list[dict] = []

    def clear(self):
        self.event = None
        self.started = 0.0
        self.revision = None
        self.reflex_triggers = None
        self.last_captured = None
        self.finished_at = None
        self.bars.clear()
        self.followup.clear()
        self.action_order.clear()
        self.intervening.clear()

    def begin(self, event, cues, signal, *, reflex_triggers: int | None = None):
        self.clear()
        self.event = event
        self.started = signal.captured
        self.revision = getattr(signal, 'revision', None)
        self.reflex_triggers = reflex_triggers
        self.last_captured = signal.captured
        self.bars = {i: (cues[i], level, []) for i, level in signal.match.cue_levels if level > 0 or cues[i].anchored}

    def record_edge(self, key: str, down: bool, now: float, *,
                    active_event: dict | None = None,
                    source: str | None = None,
                    reflex_triggers: int | None = None) -> None:
        event = self.event
        if not event:
            return
        if (self.reflex_triggers is not None and reflex_triggers is not None
                and reflex_triggers != self.reflex_triggers):
            self.clear()
            return
        state = event.get('state')
        if state in ('active', 'suspended'):
            if down:
                at_ms = max(0, round((now - self.started) * 1000))
                if active_event is event:
                    if len(self.action_order) < MAX_ACTION_ORDER:
                        self.action_order.append(dict(control=key, at_ms=at_ms))
                        event['action_order'] = [dict(item) for item in self.action_order]
                elif len(self.intervening) < MAX_INTERVENING_INPUTS:
                    self.intervening.append(dict(control=key, at_ms=at_ms, source=source or 'input'))
            return
        if state != 'finished' or not event.get('presses'):
            self.clear()
            return
        if self.finished_at is None:
            self.finished_at = now
            event['finished_at_ms'] = max(0, round((now - self.started) * 1000))
        if down and len(self.intervening) < MAX_INTERVENING_INPUTS:
            at_ms = max(0, round((now - self.started) * 1000))
            self.intervening.append(dict(control=key, at_ms=at_ms, source=source or 'input'))

    def observe(self, cues, signal, *, reflex_triggers: int | None = None):
        event = self.event
        if not event:
            return
        if (self.reflex_triggers is not None and reflex_triggers is not None
                and reflex_triggers != self.reflex_triggers):
            self.clear()
            return
        revision = getattr(signal, 'revision', None)
        if self.revision is not None and revision is not None and revision != self.revision:
            self.clear()
            return
        captured = signal.captured
        if self.last_captured is not None:
            gap = captured - self.last_captured
            if gap < 0 or (self.finished_at is not None and gap > self.max_gap_sec):
                self.clear()
                return
        self.last_captured = captured
        if event['state'] in ('active', 'suspended'):
            return
        if event['state'] != 'finished' or not event['presses']:
            self.clear()
            return
        if self.finished_at is None:
            self.finished_at = captured
            event.setdefault('finished_at_ms', max(0, round((captured - self.started) * 1000)))
        if captured - self.finished_at > self.settled_window_sec:
            self.clear()
            return
        # A removed or hidden sensor is inconclusive. Never pair observations
        # across a different bar, occlusion, focus loss, interruption, or subsequent reflex.
        levels = dict(signal.match.cue_levels)
        frame_seq = getattr(signal, 'seq', None)
        at_ms = max(0, round((captured - self.started) * 1000))
        for index, (bar, before, samples) in tuple(self.bars.items()):
            level = levels.get(index)
            if level is None or (level == 0 and not bar.anchored) or index >= len(cues) or cues[index] != bar:
                del self.bars[index]
                continue
            samples.append(level)
            if len(samples) >= bar.confirmations:
                initial_after = median(samples)
                event['observed_bars'] = {
                    **event.get('observed_bars', {}),
                    index: dict(before=before, after=initial_after, at_ms=at_ms),
                }
                del self.bars[index]
                self.followup[index] = _FollowupBar(
                    bar=bar, before=before, initial_after=initial_after,
                    initial_at_ms=at_ms, initial_frame=frame_seq,
                )
        for index, track in tuple(self.followup.items()):
            if track.initial_at_ms == at_ms and (frame_seq is None or track.initial_frame == frame_seq):
                continue
            level = levels.get(index)
            bar = track.bar
            if level is None or (level == 0 and not bar.anchored) or index >= len(cues) or cues[index] != bar:
                del self.followup[index]
                continue
            delta = level - track.initial_after
            if abs(delta) < SETTLED_MIN_DELTA:
                track.reset_run()
                continue
            if (track.anchor is None
                    or abs(level - track.anchor) > SETTLED_BAND
                    or delta * (track.anchor - track.initial_after) <= 0):
                track.anchor = level
                track.onset_at_ms = at_ms
                track.onset_frame = frame_seq
                track.run = [level]
            else:
                track.run.append(level)
            if len(track.run) >= max(2, bar.confirmations):
                settled_after = round(median(track.run), 4)
                entry = dict(
                    before=track.before,
                    initial_after=track.initial_after,
                    initial_at_ms=track.initial_at_ms,
                    after=settled_after,
                    delta=round(settled_after - track.initial_after, 4),
                    onset_at_ms=track.onset_at_ms,
                    at_ms=at_ms,
                    after_finish_ms=max(0, round((captured - self.finished_at) * 1000)),
                    confirmations=len(track.run),
                    window_ms=round(self.settled_window_sec * 1000),
                    source=_bar_source(index, bar),
                    intervening_presses=[dict(p) for p in self.intervening if p['at_ms'] <= at_ms],
                    relation='post_action_observation',
                )
                if track.initial_frame is not None:
                    entry['initial_frame'] = track.initial_frame
                if track.onset_frame is not None:
                    entry['onset_frame'] = track.onset_frame
                if frame_seq is not None:
                    entry['frame'] = frame_seq
                event['settled_bars'] = {
                    **event.get('settled_bars', {}),
                    index: entry,
                }
                del self.followup[index]
        if not self.bars and not self.followup:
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
