"""Actor-defined horizontal fill indicators evaluated on authorized viewport frames."""
from __future__ import annotations

from dataclasses import dataclass

import cv2
import numpy as np
from pydantic import Field, model_validator

from .action_space import ActionChunk, LiveDispatchControl
from .policy import Box, Contract


class RemainingBar(Contract):
    region: Box
    min_fill: float = Field(gt=0, le=1, description='Minimum stripe fraction at the new position.')
    max_delta: float = Field(ge=0, lt=1, description='Max fill difference from exactly one old bar.')


class NoDepletionResponse(Contract):
    """One alternate action after actual presses fail to lower a continuously visible goal."""

    control: LiveDispatchControl
    min_presses: int = Field(ge=1)
    after_ms: int = Field(gt=0, description='From the first actual press of control in this interval.')
    action: ActionChunk

    @model_validator(mode='after')
    def finite(self):
        if self.action.repeat:
            raise ValueError('The no-depletion response must end before resuming the base policy.')
        return self


class GaugeTrigger(Contract):
    """Watch a narrow band for a sustained horizontal stripe. Run the chosen action on entry."""

    region: Box
    additional_regions: list[Box] = Field(default_factory=list, description=(
        'Other goal bars appearing together. All must confirm on entry. Track durable drops independently '
        'by position. A missing bar earns no credit. Release on loss of the entire group.'))
    remaining_bar: RemainingBar | None = Field(default=None, description=(
        'If a group collapses into one relocated bar of the same size, verify the new position '
        'against the old fill. Preserve the current action without replaying entry.'))
    min_value: int = Field(default=170, ge=0, le=255)
    max_saturation: int = Field(default=80, ge=0, le=255)
    min_fill: float = Field(default=.7, gt=0, le=1)
    confirmations: int = Field(default=2, ge=1, le=30)
    action: ActionChunk
    depletion_step: float | None = Field(default=None, gt=0, lt=1, description=(
        'If decreasing this left-anchored gauge is the goal, track durable losses of this fraction. '
        'Omit for a player health bar or incidental animated indicators.'))
    stable_ms: int = Field(default=220, ge=100, le=2000)
    release_on_loss_ms: int | None = Field(default=None, ge=50, le=5000, description=(
        'When all monitored bars disappear for this duration, end only this entry action and notify the Actor. Independent responses continue.'))

    @property
    def regions(self) -> tuple[Box, ...]:
        return (self.region, *self.additional_regions)

    @model_validator(mode='after')
    def unique_regions(self):
        if self.remaining_bar:
            end = self.remaining_bar.region
            if not self.additional_regions or not self.release_on_loss_ms:
                raise ValueError('Relocation needs multiple initial bars and release_on_loss_ms.')
            if end in self.regions or any((r.width, r.height) != (end.width, end.height) for r in self.regions):
                raise ValueError('The remaining bar needs a new position with the same measurement dimensions.')
        if len(set(self.regions)) != len(self.regions):
            raise ValueError('Each monitored gauge needs its own region.')
        return self


@dataclass(frozen=True)
class GaugeLevel:
    fill: float
    anchored_fill: float | None


@dataclass(frozen=True)
class GaugeReading:
    fill: float
    entered: bool
    onset: float | None
    anchored_fill: float | None = None
    lost: bool = False
    visible_on_first_frame: bool = False
    additional: tuple[GaugeLevel, ...] = ()
    remaining_index: int | None = None
    pending_entry: bool = False

    @property
    def levels(self) -> tuple[GaugeLevel, ...]:
        return (GaugeLevel(self.fill, self.anchored_fill), *self.additional)


class _Band:
    """Anchor one independent horizontal run to its left edge and row on entry."""

    def __init__(self, region: Box, scale: float):
        x, y = round(region.x * scale), round(region.y * scale)
        self.crop = (slice(y, max(y+1, round((region.y+region.height)*scale))),
                     slice(x, max(x+1, round((region.x+region.width)*scale))))
        self.anchor = None
        self.clipped: tuple[int, int, int] | None = None
        self.longest: tuple[int, int, int] | None = None

    def sample(self, bgr, config: GaugeTrigger) -> GaugeLevel:
        self.clipped = self.longest = None
        hsv = cv2.cvtColor(bgr[self.crop], cv2.COLOR_BGR2HSV)
        selected = (hsv[..., 1] <= config.max_saturation) & (hsv[..., 2] >= config.min_value)
        edges = np.diff(np.pad(selected.view(np.int8), ((0, 0), (1, 1))), axis=1)
        rows, starts = np.where(edges == 1)
        lengths = np.where(edges == -1)[1] - starts
        width = selected.shape[1]
        if not lengths.size:
            return GaugeLevel(0., None)
        longest = int(lengths.argmax())
        self.origin = int(starts[longest]), int(rows[longest])
        left = self.crop[1].start + self.origin[0]
        self.longest = (left, self.crop[0].start + self.origin[1], left + int(lengths[longest]))
        fill = float(lengths[longest] / width)
        anchored = None
        if self.anchor is not None:
            x, y = self.anchor
            # A brighter or longer stripe elsewhere must not displace this run.
            matched = np.flatnonzero((np.abs(starts-x) <= 1) & (np.abs(rows-y) <= 1))
            if matched.size:
                best = matched[lengths[matched].argmax()]
                anchored = float(lengths[best] / width)
                if starts[best] == 0:
                    left = self.crop[1].start
                    self.clipped = (left, self.crop[0].start + int(rows[best]), left + int(lengths[best]))
        return GaugeLevel(fill, anchored)


class _Relocation:
    """Match a remaining bar at a new position by its prior fill, shape and origin."""

    def __init__(self, rule: RemainingBar, scale: float):
        self.rule = rule
        self.band = _Band(rule.region, scale)
        self.previous: tuple[GaugeLevel, ...] = ()
        self.pending = None
        self.streak = 0
        self.index: int | None = None

    def _candidate(self, new, source) -> int | None:
        if new.fill < self.rule.min_fill:
            return None
        matches = []
        for i, old in enumerate(self.previous):
            if old.anchored_fill is None or abs(old.anchored_fill - new.fill) > self.rule.max_delta:
                continue
            origin = source[i].anchor
            if origin and all(abs(a-b) <= 1 for a, b in zip(origin, self.band.origin)):
                matches.append(i)
        return matches[0] if len(matches) == 1 else None

    def _is_tail(self, band: _Band) -> bool:
        # A relocated stripe can extend into the old crop. Its clipped end is
        # the same run in absolute pixel coordinates, not a second short bar.
        if not band.clipped or not self.band.longest:
            return False
        x, y, end = band.clipped
        left, row, right = self.band.longest
        return left < x and y == row and end <= right

    def observe(self, bgr, config: GaugeTrigger, source, levels) -> tuple[GaugeLevel, ...]:
        new = self.band.sample(bgr, config)
        if self.index is None:
            if new.fill >= self.rule.min_fill:
                levels = tuple(GaugeLevel(level.fill, None) if self._is_tail(band) else level
                               for level, band in zip(levels, source, strict=True))
            if any(level.anchored_fill for level in levels):
                self.previous = levels
                self.pending = None
                self.streak = 0
                return levels
            index = self._candidate(new, source)
            if index is None or index != self.pending:
                self.streak = 0
            self.pending = index
            if index is None:
                return levels
            self.streak += 1
            if self.streak < config.confirmations:
                return levels
            self.index = index
            self.band.anchor = self.band.origin
            new = GaugeLevel(new.fill, new.fill)
        # Preserve the source index and suppress stale origin matches permanently.
        return tuple(new if i == self.index else GaugeLevel(0., None) for i in range(len(source)))


class GaugeDetector:
    """Require simultaneous confirmation. Never substitute a missing bar with another one."""

    def __init__(self, config: GaugeTrigger, scale: float, *, review_bgr=None):
        self.config = config
        self.bands = tuple(_Band(region, scale) for region in config.regions)
        self.relocation = _Relocation(config.remaining_bar, scale) if config.remaining_bar else None
        self.streak = 0
        self.onset = None
        # Only absence can be established by an earlier review. All positive
        # confirmations come from frames after the detector was published.
        self.armed = review_bgr is not None and all(
            band.sample(review_bgr, config).fill < config.min_fill for band in self.bands)
        self._first_visible = self.armed
        self.triggered = False
        self.missing_since = None
        self._terminal: GaugeReading | None = None

    def _entry(self, levels: tuple[GaugeLevel, ...], now: float) -> tuple[GaugeLevel, ...]:
        present = [level.fill >= self.config.min_fill for level in levels]
        if not all(present):
            if not any(present):
                self.armed = True
            self._first_visible = False
            self.streak = 0
            self.onset = None
        elif self.armed:
            if self.streak == 0:
                self.onset = now
            self.streak += 1
            self.triggered = self.streak >= self.config.confirmations
            if self.triggered and (self.config.depletion_step or self.config.release_on_loss_ms):
                for band in self.bands:
                    band.anchor = band.origin
                return tuple(GaugeLevel(level.fill, level.fill) for level in levels)
        return levels

    def is_visible(self, reading: GaugeReading) -> bool:
        if not reading.entered or reading.lost:
            return False
        if self.config.depletion_step or self.config.release_on_loss_ms:
            return any(level.anchored_fill is not None for level in reading.levels)
        return any(level.fill >= self.config.min_fill for level in reading.levels)

    def observe(self, bgr, now: float) -> GaugeReading:
        # Keep terminal loss observable even if the first frame was coalesced.
        if self._terminal is not None:
            return self._terminal
        levels = tuple(band.sample(bgr, self.config) for band in self.bands)
        if not self.triggered:
            levels = self._entry(levels, now)
        if self.triggered and self.relocation:
            levels = self.relocation.observe(bgr, self.config, self.bands, levels)
        lost = False
        if self.triggered and self.config.release_on_loss_ms is not None:
            if any(level.anchored_fill is not None for level in levels):
                self.missing_since = None
            elif self.missing_since is None:
                self.missing_since = now
            elif (now-self.missing_since)*1000 >= self.config.release_on_loss_ms:
                lost = True
        reading = GaugeReading(levels[0].fill, self.triggered, self.onset, levels[0].anchored_fill,
                               lost=lost, visible_on_first_frame=self._first_visible, additional=levels[1:],
                               remaining_index=self.relocation.index if self.relocation else None)
        if lost:
            self._terminal = reading
        return reading


class GaugeProgress:
    """Accept only persistent, new lows following an action on a visible, anchored gauge."""

    def __init__(self, config: GaugeTrigger, initial: float):
        self.config = config
        self.best = initial
        self.last_reading = None
        self.since = None
        self.ceiling = None
        self.controls: set[str] = set()
        self.held: set[str] = set()
        self.history: list[dict] = []

    def relocate(self, fill: float | None) -> None:
        # A layout change is not evidence of damage. Retain ongoing holds but
        # never credit a pre-move tap or a partial comparison across the move.
        self.since = self.ceiling = None
        self.controls.clear()
        if fill is not None:
            self.best = min(self.best, fill)

    def record_edge(self, control: str, down: bool) -> None:
        """A held action can affect several successive, independently verified lows."""
        if down:
            self.controls.add(control)
            self.held.add(control)
        else:
            self.held.discard(control)

    def closing_levels(self, captured: float) -> dict:
        levels = dict(lowest_confirmed=round(self.best, 4), drops=len(self.history))
        if self.last_reading is not None:
            fill, frame, seen_at = self.last_reading
            levels.update(last_observed=round(fill, 4), last_frame=frame,
                          last_seen_ms=round((captured-seen_at)*1000))
        return levels

    def update(self, reading: GaugeReading | GaugeLevel | None, frame: int, captured: float) -> dict | None:
        fill = reading.anchored_fill if reading else None
        if fill is not None:
            self.last_reading = fill, frame, captured
        if not (self.controls or self.held) or not fill or self.best - fill < self.config.depletion_step:
            self.since = None
            return None
        if self.since is None:
            self.since = captured
            self.ceiling = fill
        else:
            self.ceiling = max(self.ceiling, fill)
        if (captured - self.since) * 1000 < self.config.stable_ms:
            return None
        record = dict(frame=frame, before=round(self.best, 4), after=round(self.ceiling, 4),
                      controls=sorted(self.controls | self.held), stable_ms=round((captured-self.since)*1000))
        if self.held:
            record['held'] = sorted(self.held)
        self.history.append(record)
        self.controls.clear()
        self.best, self.since = self.ceiling, None
        return record
