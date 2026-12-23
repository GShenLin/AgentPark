"""Confirm perspective change when low-resolution dense flow suggests a standstill."""
from __future__ import annotations

from collections import deque

import cv2
import numpy as np

from .travel import STILLNESS_SECONDS


_SIZE = (192, 108)
_MAX_GAP = .18  # Separate discontinuous samples as in the capture trace.
_MIN_GROWTH_PX = 1.25
_MASK = np.zeros(_SIZE[::-1], np.uint8)
_MASK[6:99, 8:184] = 255
_MASK[36:, 56:136] = 0  # Same central foreground exclusion as the dense motion estimator.
_LK = dict(winSize=(13, 13), maxLevel=2, criteria=(cv2.TERM_CRITERIA_COUNT | cv2.TERM_CRITERIA_EPS, 14, .03))


_BACKGROUND = np.ones((54, 96), dtype=bool)
_BACKGROUND[18:51, 28:68] = False


def matches_view(previous: np.ndarray | None, current: np.ndarray | None, *, menu=False) -> bool:
    if previous is None or current is None:
        return False
    # A blank transition has no landmarks to compare.
    regions = (_BACKGROUND, ~_BACKGROUND) if menu else (_BACKGROUND,)
    return all(np.ptp(previous[region]) and np.ptp(current[region])
               and similar_background(previous, current, region) for region in regions)


def similar_background(before: np.ndarray, after: np.ndarray, mask: np.ndarray) -> bool:
    """Compare aligned grayscale views outside the animated avatar."""
    a, b = (image[mask].astype(np.float32) for image in (before, after))
    if np.mean(np.abs(b - a)) >= 13.0:
        return False
    a -= np.mean(a)
    b -= np.mean(b)
    denom = float(np.linalg.norm(a) * np.linalg.norm(b))
    return denom <= 1e-6 or float(np.dot(a, b) / denom) >= .85


def _track(before: np.ndarray, after: np.ndarray, points: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    end, seen, _ = cv2.calcOpticalFlowPyrLK(before, after, points, None, **_LK)
    back, returned, _ = cv2.calcOpticalFlowPyrLK(after, before, end, None, **_LK)
    valid = (seen & returned).ravel().astype(bool)
    valid &= np.linalg.norm(back - points, axis=2).ravel() < 1.25
    x, y = end[:, 0].T
    valid &= (x >= 0) & (x < _SIZE[0]) & (y >= 0) & (y < _SIZE[1])
    return end, valid


def expanding_background(first: np.ndarray, middle: np.ndarray, last: np.ndarray) -> bool:
    """Require distributed features separating in both halves of the same window.

    Pairwise distance cancels a common camera translation. Long baselines avoid
    treating motion within a single animated patch as evidence for the scene.
    """
    start = cv2.goodFeaturesToTrack(first, 100, .01, 6, mask=_MASK)
    if start is None or len(start) < 12:
        return False
    mid, good = _track(first, middle, start)
    if good.sum() < 12:
        return False
    start, mid = start[good], mid[good]
    # Each independent growing pair must move at least one endpoint by
    # half the minimum distance. Avoid a second LK pass at a stationary wall.
    if np.count_nonzero(np.linalg.norm(mid - start, axis=2) > _MIN_GROWTH_PX / 2) < 3:
        return False
    end, good = _track(middle, last, mid)
    if good.sum() < 12:
        return False
    a, b, c = (p[good, 0] for p in (start, mid, end))
    i, j = np.triu_indices(len(a), 1)
    before = np.linalg.norm(a[i] - a[j], axis=1)
    wide = before >= _SIZE[0] / 4
    if wide.sum() < 12:
        return False
    i, j, before = i[wide], j[wide], before[wide]
    between = np.linalg.norm(b[i] - b[j], axis=1)
    after = np.linalg.norm(c[i] - c[j], axis=1)
    # Demand a majority of the same pairs expanding beyond tracking noise
    # in each half. A flash, a single jump or a bob returning to origin fails.
    margin = np.maximum(_MIN_GROWTH_PX, .02 * before)
    expanding = (between - before > margin) & (after - between > margin)
    if expanding.sum() * 2 <= len(before):
        return False
    # One stray corner opposite a moving cluster can produce many long pairs.
    # Require at least three independent baselines. The bottom half may
    # legitimately lack texture, so do not insist on specific quadrants.
    support: set[int] = set()
    for left, right in zip(i[expanding], j[expanding]):
        if left not in support and right not in support:
            support.update((left, right))
            if len(support) >= 6:
                return True
    return False


class SceneExpansion:
    """Short history for an uninterrupted movement with no commanded turn."""

    def __init__(self):
        self._samples: deque[tuple[float, np.ndarray]] = deque(maxlen=120)
        self._epoch: int | None = None

    def record(self, gray: np.ndarray, now: float, epoch: int | None) -> bool:
        """Return whether dense flow can keep its anchors from the previous sample."""
        samples = self._samples
        if epoch != self._epoch or (samples and not 0 < now - samples[-1][0] <= _MAX_GAP):
            samples.clear()
            self._epoch = epoch
        if epoch is None:
            return False
        current = cv2.resize(gray, _SIZE, interpolation=cv2.INTER_AREA)
        samples.append((now, current))
        while len(samples) > 1 and now - samples[1][0] >= STILLNESS_SECONDS:
            samples.popleft()
        return len(samples) > 1

    def expanding(self) -> bool:
        """Run feature tracking only for a short-window stall candidate."""
        samples = self._samples
        if not samples or samples[-1][0] - samples[0][0] < STILLNESS_SECONDS:
            return False
        now, current = samples[-1]
        center = (samples[0][0] + now) / 2
        _, middle = min(samples, key=lambda s: abs(s[0] - center))
        return expanding_background(samples[0][1], middle, current)
