"""Visual displacement during movement. Evidence only, never an arrival or an input."""
from __future__ import annotations

from dataclasses import dataclass

import cv2
import numpy as np


@dataclass(frozen=True)
class MovementSample:
    span_ms: int
    tracks: int
    median_px: float
    p75_px: float


class MotionEvidence:
    """Compare distributed features over a held interval without commanded camera turns."""

    def __init__(self):
        self._start = None
        self._gray = None
        self._epoch = None

    def reset(self):
        self._start = self._gray = self._epoch = None

    def observe(self, pixels, now, epoch) -> MovementSample | None:
        if self._epoch != epoch:
            self.reset()
        if self._start is not None and now - self._start < .5:
            return None
        small = cv2.resize(pixels, (256, 144), interpolation=cv2.INTER_AREA)
        gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
        start, before = self._start, self._gray
        self._start, self._gray, self._epoch = now, gray, epoch
        if start is None or now - start > .8:
            return None
        return self._measure(before, gray, round((now-start)*1000))

    @staticmethod
    def _measure(before, after, span_ms):
        # Ignore outer chrome. A single textured patch (avatar, cursor, HUD)
        # cannot establish the scene's displacement on its own.
        mask = np.zeros_like(before)
        mask[14:-14, 12:-12] = 255
        points = cv2.goodFeaturesToTrack(before, 120, .009, 9, mask=mask)
        if points is None:
            return None
        lk = dict(winSize=(15, 15), maxLevel=2,
                  criteria=(cv2.TERM_CRITERIA_EPS | cv2.TERM_CRITERIA_COUNT, 12, .03))
        end, ok, _ = cv2.calcOpticalFlowPyrLK(before, after, points, None, **lk)
        back, found, _ = cv2.calcOpticalFlowPyrLK(after, before, end, None, **lk)
        good = (ok & found).ravel().astype(bool)
        good &= np.linalg.norm(back-points, axis=2).ravel() < 1
        src, dst = points[good, 0], end[good, 0]
        if len(src) < 12:
            return None
        quadrants = (src[:, 0] >= 128).astype(int) + 2 * (src[:, 1] >= 72)
        if np.count_nonzero(np.bincount(quadrants, minlength=4) >= 3) < 3:
            return None
        d = np.linalg.norm(dst-src, axis=1)
        median, p75 = np.percentile(d, [50, 75])
        return MovementSample(span_ms, len(src), round(float(median), 2), round(float(p75), 2))
