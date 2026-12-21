"""Measure actor-selected visual onsets. This detector never owns an input device."""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from time import perf_counter
from typing import Literal

import cv2
import numpy as np
from pydantic import Field, model_validator

from src.native import computer_use as native_cu
from .action_space import ActionChunk, ChunkAction, LiveDispatchControl
from .bar_state import BarTrack, Depletion
from .cue_diagnostics import CueDiagnostics
from .policy import Box, Contract


class ColorProbe(Contract):
    region: Box
    hue: int = Field(ge=0, lt=360, description='Hue in degrees, e.g. green 120.')
    tolerance: int = Field(default=22, ge=1, le=180, description='Degrees either side. Use 180 for any hue.')
    min_saturation: int = Field(default=128, ge=0, le=255)
    max_saturation: int = Field(default=255, ge=0, le=255)
    min_value: int = Field(default=160, ge=0, le=255)
    max_value: int = Field(default=255, ge=0, le=255)
    pattern: Literal['area', 'horizontal', 'vertical', 'left_bar'] = Field(default='area',
        description='Area fraction, thin bright line coverage, or filled fraction from the left edge.')

    @model_validator(mode='after')
    def validate_range(self):
        if self.min_saturation > self.max_saturation:
            raise ValueError('Minimum saturation exceeds maximum saturation.')
        if self.min_value > self.max_value:
            raise ValueError('Minimum brightness exceeds maximum brightness.')
        return self


class Presence(ColorProbe):
    min_fraction: float = Field(gt=0, le=1)


class ReturnLevel(Contract):
    level: float = Field(ge=0., le=1., description='Absolute fraction to recover to: at or below for a rise, at or above for a fall.')
    stable_ms: int = Field(ge=1, le=30000)


class HoldCondition(Contract):
    control: LiveDispatchControl
    min_ms: int = Field(ge=1, le=60000)
    released_within_ms: int = Field(default=0, ge=0, le=30000,
        description='Zero requires the control to still be down at capture.')


class PositionSwitch(Contract):
    axis: Literal['x', 'y']
    at: float = Field(gt=0, lt=1, description='Fraction from the left or top of this cue region.')
    control: LiveDispatchControl


@dataclass(frozen=True)
class CueEdge:
    index: int
    confirmed_ms: int = 0
    centroid_xy: tuple[float, float] | None = None
    damped: bool = False


class ColorCue(ColorProbe):
    depletion: Depletion | None = Field(default=None, description=(
        'Optional left_bar below experiment. Requires a separate stable HUD marker in requires. '
        'Track empty and refilling through confirmed recovery. The response should remain usable.'))

    @property
    def anchored(self):
        if not self.requires:
            return False
        a, b = self.region, self.requires.region
        return (a.x+a.width <= b.x or b.x+b.width <= a.x
                or a.y+a.height <= b.y or b.y+b.height <= a.y)

    during_gauge: bool = Field(default=False, description=(
        'Only evaluate while an entered on_gauge target is still visible. '
        'Clear measurement history during approach, gaps and after loss.'))
    after_hold: HoldCondition | None = Field(default=None, description=(
        'At visual onset confirmation require an actual sustained input, e.g. while guarding. '
        'Uses the latest press at capture time. Planned steps do not count.'))
    requires: Presence | None = Field(default=None, description=(
        'Independent visible marker required in the same frame, e.g. a second HUD stripe. '
        'Absence resets the measurement and cannot trigger the response.'))
    rise: float | None = Field(default=None, gt=0, le=1, description='Minimum increase in color area fraction.')
    fall: float | None = Field(default=None, gt=0, le=1, description='Minimum decrease in color area fraction.')
    below: float | None = Field(default=None, gt=0, lt=1, description=(
        'For left_bar only. Fire on a confirmed crossing from above. Give exactly one of rise, fall, below.'))
    confirmations: int = Field(default=3, ge=1, le=60, description='Consecutive frames on each side of below.')
    on_visible_below: bool = Field(default=False, description=(
        'Also respond if a newly visible left_bar is already below the threshold. '
        'Zero requires a visible independent non-overlapping marker. Confirm across frames.'))
    recheck_below_ms: int = Field(default=0, ge=0, le=30000, description=(
        'When cooldown or higher priority blocks below, keep checking fresh visible low readings for '
        'at most this long from the crossing. Fire once if both allow. Zero discards the crossing.'))
    retry_below: int = Field(default=0, ge=0, description=(
        'Maximum extra responses when this bar remains visibly below after a completed response. '
        'Requires confirmed low post-action readings and a fresh reading after cooldown.'))
    window_ms: int = Field(default=0, ge=0, le=2000,
        description='Detect total change within this time. Zero compares consecutive frames.')
    sustain_ms: int = Field(default=0, ge=0, le=5000, description=(
        'For rise or fall, require the observed change to persist this long from its original baseline. '
        'Once confirmed, rearm only after it recedes. Zero reacts on the first edge.'))
    end_when: ReturnLevel | None = Field(default=None, description=(
        'End this reaction early when the triggering color recedes for stable_ms. '
        'Plan a finite response for the maximum duration. Unsent steps are skipped.'))
    delay_ms: int = Field(default=0, ge=0, le=5000,
        description='Release the base controls immediately, defer the first press by this offset.')
    recovery_ms: int = Field(default=0, ge=0, le=5000,
        description='Keep base input released for this long after the last response step.')
    control: LiveDispatchControl
    position_switch: PositionSwitch | None = Field(default=None, description=(
        'Area rise only. If the centroid of matching pixels at confirmation is at or beyond the '
        'specified axis fraction, replace only the first control. Both branches share one cooldown.'))
    hold_ms: int = Field(default=90, ge=30, le=30000)
    cooldown_ms: int = Field(default=400, ge=50, le=60000)
    priority: int = Field(default=0, ge=0, description=(
        'Higher wins simultaneous visual cues. While active, discard lower-priority cues without replay. '
        'Does not block explicit take_over. Equal values keep list order for ties.'))
    priority_ms: int | None = Field(default=None, gt=0, description=(
        'Limit priority to this initial portion of the response. Omit for its full duration.'))
    end_pan: bool = Field(default=False, description=(
        'On trigger end the current manual turn at its actual heading. New turns remain available.'))
    refresh_review: bool = Field(default=False, description=(
        'On trigger discard an in-flight decision based on the earlier view and request a fresh review. '
        'Useful if this response changes movement or aim. Does not cancel the response.'))
    restart_loop: bool = Field(default=False, description='After responding, resume a repeating chunk at repeat_from_ms.')
    resume_within_ms: int = Field(default=0, ge=0, le=30000, description=(
        'If interrupted by another reaction, resume only later presses within this pause budget. '
        'Zero cancels them. Only the latest suspended sequence can resume.'))
    follow_up: list[ChunkAction] = Field(default_factory=list, max_length=15,
        description='Additional local actions relative to onset. Use at_ms=0 for a simultaneous chord.')

    def response(self, *, alternate: bool = False) -> ActionChunk:
        control = self.control
        if alternate:
            if self.position_switch is None:
                raise ValueError('Alternate control requires position_switch.')
            control = self.position_switch.control
        first = ChunkAction(control=control, duration_ms=self.hold_ms, at_ms=self.delay_ms)
        return ActionChunk(steps=[first, *self.follow_up], preempt_movement=True)

    @model_validator(mode='after')
    def validate_response(self):
        if sum(x is not None for x in (self.rise, self.fall, self.below)) != 1:
            raise ValueError('Specify exactly one of rise, fall or below.')
        if self.below and (self.pattern != 'left_bar' or self.window_ms or self.sustain_ms):
            raise ValueError('below requires left_bar and uses confirmations instead of window_ms or sustain_ms.')
        if self.depletion:
            if not self.anchored or not self.below or self.depletion.resume_at < self.below:
                raise ValueError('Depletion needs an independent marker and resume_at >= below.')
            if not self.response().controls_used().isdisjoint(self.depletion.avoid):
                raise ValueError('The depletion response must use available controls.')
        if self.recheck_below_ms and self.below is None:
            raise ValueError('recheck_below_ms requires a below threshold.')
        if self.on_visible_below and self.below is None:
            raise ValueError('on_visible_below requires a below threshold.')
        if self.position_switch:
            if self.pattern != 'area' or self.rise is None:
                raise ValueError('position_switch requires an area rise.')
            if self.position_switch.control == self.control:
                raise ValueError('position_switch requires a distinct alternate control.')
            self.response(alternate=True)  # Overlap checks apply to both possible timelines.
        response = self.response()  # Validate the complete timeline, including overlapping presses.
        if self.retry_below and (self.below is None or self.cooldown_ms <= response.duration_ms + self.recovery_ms):
            raise ValueError('retry_below requires below and a cooldown longer than the response and recovery.')
        if self.priority_ms and (not self.priority or self.priority_ms > response.duration_ms):
            raise ValueError('priority_ms needs positive priority and cannot exceed response duration.')
        if self.end_when:
            if self.below is not None or self.pattern == 'left_bar' or self.resume_within_ms:
                raise ValueError('end_when is for continuous rise/fall responses without suspension.')
            if self.end_when.stable_ms >= response.duration_ms:
                raise ValueError('end_when must be achievable within the response.')
        return self


def color_mask(hsv: np.ndarray, cue: ColorProbe) -> np.ndarray:
    matches = ((hsv[..., 1] >= cue.min_saturation) & (hsv[..., 1] <= cue.max_saturation)
               & (hsv[..., 2] >= cue.min_value) & (hsv[..., 2] <= cue.max_value))
    if cue.tolerance < 180:
        delta = np.abs(hsv[..., 0].astype(np.int16)*2 - cue.hue)
        matches &= np.minimum(delta, 360-delta) <= cue.tolerance
    return matches


def color_fraction(hsv: np.ndarray, cue: ColorProbe, matches: np.ndarray, radius: int) -> float:
    """A line must be brighter than both sides. Broad colors and single edges do not count."""
    if cue.pattern == 'vertical':
        hsv = hsv.transpose(1, 0, 2)
        matches = matches.T
    if cue.pattern == 'area':
        return float(matches.mean())
    if cue.pattern == 'left_bar':
        lengths = np.logical_and.accumulate(matches, axis=1).sum(axis=1)
        return float(lengths.max()/matches.shape[1])
    r = min(radius, (hsv.shape[0]-1)//2)
    if not r:
        return 0.
    brightness = hsv[..., 2].astype(np.int16)
    flank = np.maximum(brightness[:-2*r], brightness[2*r:])
    bright = brightness[r:-r] - flank >= 24
    return float((matches[r:-r] & bright).mean(axis=1).max())


class ColorOnsets:
    """One observation per fresh cropped frame. Break priority ties in declaration order."""

    def __init__(self, cues: list[ColorCue], scale: float):
        self.cues = cues
        self.radius = max(1, round(10*scale))

        def crop(b):
            x, y = round(b.x*scale), round(b.y*scale)
            return (slice(y, max(y+1, round((b.y+b.height)*scale))),
                    slice(x, max(x+1, round((b.x+b.width)*scale))))

        self.regions = [crop(c.region) for c in cues]
        self.markers = [crop(c.requires.region) if c.requires else None for c in cues]
        self.history: list[deque[tuple[float, float]]] = [deque() for _ in cues]
        self.active = [cue.on_visible_below for cue in cues]
        self.streaks = [0] * len(cues)
        self.candidates: list[tuple[float, float] | None] = [None] * len(cues)
        self.bars = {i: BarTrack() for i, cue in enumerate(cues) if cue.below}
        self.readings = {}
        self.edges: list[CueEdge] = []
        self.levels: dict[int, float] = {}
        self.response_levels: dict[int, float] = {}
        self.diag = CueDiagnostics(len(cues))
        self.fire_times: list[deque[float]] = [deque(maxlen=6) for _ in cues]
        self.effective_limits: list[float | None] = [c.rise or c.fall for c in cues]
        self._carried_history: list[bool] = [False] * len(cues)

    def diagnostics(self) -> tuple[dict, ...]:
        return self.diag.snapshot(self.cues)

    @staticmethod
    def _same_signal(a: ColorCue, b: ColorCue) -> bool:
        if (a.pattern != b.pattern or a.control != b.control
                or (a.rise is not None) != (b.rise is not None)
                or (a.fall is not None) != (b.fall is not None)):
            return False
        hue_diff = abs(a.hue - b.hue)
        if min(hue_diff, 360 - hue_diff) > 15:
            return False
        ra, rb = a.region, b.region
        return not (
            ra.x + ra.width <= rb.x or rb.x + rb.width <= ra.x
            or ra.y + ra.height <= rb.y or rb.y + rb.height <= ra.y
        )

    def carry_bars(self, previous):
        # Only the capture thread mutates tracks. Changes to other cue slots
        # must not reset a continuing refill experiment or adaptive spam damping.
        for index in self.bars:
            for prior, track in previous.bars.items():
                if previous.cues[prior] == self.cues[index]:
                    self.bars[index] = track
                    break
        for index, cue in enumerate(self.cues):
            if cue.below is not None:
                continue
            for prior, old_cue in enumerate(previous.cues):
                if old_cue.below is not None or not self._same_signal(old_cue, cue):
                    continue
                if previous.fire_times[prior]:
                    self.fire_times[index] = deque(previous.fire_times[prior], maxlen=6)
                    self._carried_history[index] = True
                old_limit = previous.effective_limits[prior]
                cur_limit = self.effective_limits[index]
                if old_limit is not None and (cur_limit is None or old_limit > cur_limit):
                    self.effective_limits[index] = old_limit
                old_stat = previous.diag.items[prior]
                if old_stat.spam_dampings > 0:
                    self.diag.items[index].spam_dampings = old_stat.spam_dampings
                    self.diag.items[index].auto_raised_threshold = old_stat.auto_raised_threshold
                break

    def _confirmed(self, index: int, centroid: tuple[float, float] | None, confirmed_ms: int = 0) -> CueEdge:
        damped = self.diag.items[index].spam_dampings > 0
        if not self.cues[index].position_switch:
            return CueEdge(index, confirmed_ms, damped=damped)
        return CueEdge(index, confirmed_ms, centroid, damped=damped)

    def _crossed(self, index: int, cue: ColorCue, fraction: float) -> bool:
        if fraction == 0. and not cue.anchored:
            self.active[index] = cue.on_visible_below
            self.streaks[index] = 0
            return False
        armed = self.active[index]
        if (fraction < cue.below) != armed:
            self.streaks[index] = 0
            return False
        self.streaks[index] += 1
        if self.streaks[index] < cue.confirmations:
            return False
        self.active[index] = not armed
        self.streaks[index] = 0
        return armed

    @property
    def confirmed_ms(self):
        return self.edges[0].confirmed_ms if self.edges else 0

    def observe(self, bgr: np.ndarray, now: float | None = None, *, gauge_visible=False) -> int | None:
        timestamp = perf_counter() if now is None else now
        self.edges.clear()
        img_h, img_w = bgr.shape[:2]
        for index, (cue, region, samples) in enumerate(zip(self.cues, self.regions, self.history)):
            stat = self.diag.items[index]
            gauge_blocked = cue.during_gauge and not gauge_visible
            present = not gauge_blocked
            requires_blocked = False
            if present and cue.requires:
                m_ys, m_xs = self.markers[index]
                mx0, mx1 = max(0, m_xs.start), min(img_w, m_xs.stop)
                my0, my1 = max(0, m_ys.start), min(img_h, m_ys.stop)
                req = cue.requires
                coverage, _ = native_cu.probe_color_region(
                    bgr, x0=mx0, y0=my0, x1=mx1, y1=my1,
                    hue=req.hue, tolerance=req.tolerance,
                    min_saturation=req.min_saturation, max_saturation=req.max_saturation,
                    min_value=req.min_value, max_value=req.max_value,
                    pattern=req.pattern, radius=self.radius, compute_centroid=False,
                )
                present = coverage >= req.min_fraction
                requires_blocked = not present
            if not present:
                stat.record_gated(gauge=gauge_blocked, requires=requires_blocked)
                samples.clear()
                self.candidates[index] = None
                self.active[index] = cue.on_visible_below
                self.streaks[index] = 0
                if cue.below:
                    self.readings[index] = self.bars[index].observe(index, cue, None)
                self.levels.pop(index, None)
                self.response_levels.pop(index, None)
                continue
            ys, xs = region
            rx0, rx1 = max(0, xs.start), min(img_w, xs.stop)
            ry0, ry1 = max(0, ys.start), min(img_h, ys.stop)
            fraction, centroid = native_cu.probe_color_region(
                bgr, x0=rx0, y0=ry0, x1=rx1, y1=ry1,
                hue=cue.hue, tolerance=cue.tolerance,
                min_saturation=cue.min_saturation, max_saturation=cue.max_saturation,
                min_value=cue.min_value, max_value=cue.max_value,
                pattern=cue.pattern, radius=self.radius,
                compute_centroid=bool(cue.position_switch),
            )
            if cue.end_when or cue.recheck_below_ms or cue.retry_below:
                self.response_levels[index] = fraction
            if cue.pattern == 'left_bar':
                self.levels[index] = round(fraction, 3)
            if cue.below:
                self.readings[index] = self.bars[index].observe(index, cue, fraction)
                crossed = self._crossed(index, cue, fraction)
                stat.record_sample(fraction=fraction, delta=None, threshold=cue.below,
                                   triggered=crossed, is_below=True)
                if crossed:
                    self.edges.append(CueEdge(index))
                continue
            # A monotonic queue provides the previous minimum (rise) or maximum (fall).
            # Multiple small changes may form one event, independent of capture rate.
            value = fraction if cue.rise is not None else -fraction
            if cue.window_ms:
                while samples and timestamp-samples[0][0] > cue.window_ms/1000:
                    samples.popleft()
            limit = self.effective_limits[index] or cue.rise or cue.fall
            delta = (value - samples[0][1]) if samples else 0.0
            above = bool(samples and delta >= limit)
            fired = False
            if cue.sustain_ms:
                # Once a candidate begins, keep its baseline even after the sliding
                # window moves. A plateau is still evidence of a sustained change.
                pending = self.candidates[index]
                if pending and value - pending[1] < limit:
                    pending = None
                    self.active[index] = False
                if not pending and above:
                    pending = timestamp, samples[0][1]
                self.candidates[index] = pending
                if pending and not self.active[index] and (timestamp - pending[0])*1000 >= cue.sustain_ms:
                    self.active[index] = True
                    self.edges.append(self._confirmed(index, centroid, round((timestamp - pending[0])*1000)))
                    fired = True
            else:
                if above and not self.active[index]:
                    self.edges.append(self._confirmed(index, centroid))
                    fired = True
                self.active[index] = bool(cue.window_ms and above)
            if fired:
                times = self.fire_times[index]
                times.append(timestamp)
                while times and timestamp - times[0] > 4.5:
                    times.popleft()
                if (stat.frames >= 60 or self._carried_history[index]) and len(times) >= 4:
                    if stat.spam_dampings >= 2:
                        # Repeatedly spammed even after raising threshold twice: auto-mute for this encounter.
                        raised = 1.01
                    else:
                        raised = min(0.95, max(limit * 2.2, max(0.0, delta) * 1.4))
                    if raised > limit:
                        self.effective_limits[index] = raised
                        stat.spam_dampings += 1
                        stat.auto_raised_threshold = round(raised, 5)
                        times.clear()
            stat.record_sample(fraction=fraction, delta=max(0.0, delta), threshold=limit,
                               triggered=fired, is_below=False)
            while samples and (not cue.window_ms or samples[-1][1] >= value):
                samples.pop()
            samples.append((timestamp, value))
        if len(self.edges) > 1:
            self.edges.sort(key=lambda edge: self.cues[edge.index].priority, reverse=True)
        return self.edges[0].index if self.edges else None
