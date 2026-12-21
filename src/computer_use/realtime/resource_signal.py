"""Observe an independently visible left-filled resource. Never infer death from a bar."""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, replace

import cv2
import numpy as np
from pydantic import Field, model_validator

from .color_cues import ColorProbe, Presence, color_fraction, color_mask
from .policy import Contract


@dataclass(frozen=True)
class GaugeSample:
    level: float | None
    obscured: bool = False


class Resource(Contract):
    name: str = Field(min_length=1, max_length=60)
    bar: ColorProbe
    marker: Presence = Field(description='Independent visible HUD anchor. Missing means unknown, even for an empty bar.')
    min_loss: float = Field(default=.06, gt=0., lt=1.)

    @model_validator(mode='after')
    def checked(self):
        if self.bar.pattern != 'left_bar':
            raise ValueError('A measured resource requires a left_bar probe.')
        if self.marker.region == self.bar.region:
            raise ValueError('The visibility marker must be independent of the fill region.')
        return self

    def check(self, size: tuple[int, int]) -> None:
        self.bar.region.check(*size)
        self.marker.region.check(*size)

    def inspect(self, bgr, size) -> GaugeSample:
        return GaugeSample(self.read(bgr, size))

    def read(self, bgr: np.ndarray, size: tuple[int, int]) -> float | None:
        sx, sy = bgr.shape[1]/size[0], bgr.shape[0]/size[1]
        def measure(probe: ColorProbe) -> float:
            box = probe.region
            x, y = round(box.x*sx), round(box.y*sy)
            patch = bgr[y:round((box.y+box.height)*sy), x:round((box.x+box.width)*sx)]
            if patch.size == 0:
                raise ValueError('Resource is too small for the sampling resolution.')
            hsv = cv2.cvtColor(patch, cv2.COLOR_BGR2HSV)
            return color_fraction(hsv, probe, color_mask(hsv, probe), max(1, round(10*sy)))
        if measure(self.marker) < self.marker.min_fraction:
            return None
        return round(measure(self.bar), 4)


@dataclass(frozen=True)
class Loss:
    frame: int
    at_ms: int
    confirmed_ms: int
    before: float
    after: float
    # For progressive changes frame/at_ms marks crossing the threshold, not first contact.
    decline_from: int | None = None

    @property
    def amount(self) -> float:
        return round(self.before-self.after, 4)


DROP_WINDOW_MS = 450


class SustainedDecline:
    """Require a visible, non-increasing run across two drop windows.

    The first and last pairs independently support the endpoints. An interior pair must
    show a distinct intermediate level. No cumulative evidence survives a rebound or gap.
    """

    def __init__(self):
        self.points: deque[tuple[int, int, float]] = deque()

    def observe(self, frame, ms, level, threshold) -> Loss | None:
        pts = self.points
        if pts and level > pts[-1][2]:
            pts.clear()
        pts.append((frame, ms, level))
        while ms-pts[0][1] > 2*DROP_WINDOW_MS:
            pts.popleft()
        if len(pts) < 6:
            return None
        before = pts[1][2]
        end, at_ms, after = pts[-2]
        if before-after < threshold:
            return None
        middle = [f for f, _, value in pts if before > value > after]
        if len(middle) < 2:
            return None
        return Loss(end, at_ms, ms, before, after, decline_from=middle[0])


class ResourceHistory:
    """Two readings on each side of a drop. Do not bridge HUD gaps or isolated flashes."""

    def __init__(self, threshold: float):
        self.threshold = threshold
        self.samples = deque(maxlen=10)
        self.decline = SustainedDecline()
        self.last_ms: int | None = None
        self.pending_zero: Loss | None = None

    def observe(self, frame: int, ms: int, level: float | None, *, obscured: bool = False) -> Loss | None:
        if obscured and level is not None:
            raise ValueError('An obscured reading cannot report a fill level.')
        # Only a still-recognizable HUD with a visibly fragmented bar may defer confirmation.
        # Never interpolate a reading, carry a zero across occlusion or bridge a missing HUD.
        continuous = self.last_ms is None or 0 < ms-self.last_ms <= 180
        if level is None or not continuous:
            self.decline.points.clear()
        if obscured and self.samples and 0 < ms-self.samples[-1][1] <= 220:
            self.pending_zero = None
            self.last_ms = ms
            return None
        if level is None or not continuous:
            self.samples.clear()
            self.pending_zero = None
        self.last_ms = ms
        if level is None:
            return None
        if self.pending_zero is not None:
            # A dimming HUD may lose its bar a few frames before its anchor.
            pending = self.pending_zero
            if level == 0. and ms-pending.at_ms < 240:
                return None
            self.pending_zero = None
            self.samples.clear()
            if level == 0.:
                return replace(pending, confirmed_ms=ms)
        loss = self.decline.observe(frame, ms, level, self.threshold)
        points = self.samples
        points.append((frame, ms, level))
        while ms-points[0][1] > DROP_WINDOW_MS:
            points.popleft()
        if len(points) >= 4:
            # Largest floor sustained by two successive earlier frames.
            before = max(min(points[i][2], points[i+1][2]) for i in range(len(points)-3))
            first, onset, previous = points[-2]
            after = max(previous, level)
            if before-after >= self.threshold:
                loss = Loss(first, onset, ms, before, after)
        if loss is None:
            return None
        pair = points[-2], points[-1]
        points.clear()
        self.decline.points.clear()
        if loss.after == 0.:
            self.pending_zero = loss
            return None
        points.extend(pair)
        self.decline.points.extend(pair)
        return loss
