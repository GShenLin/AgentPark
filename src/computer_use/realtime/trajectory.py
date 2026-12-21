"""Sparse, camera-compensated motion groups. IDs are short-lived image tracks, not entity identities."""
from __future__ import annotations

from dataclasses import dataclass
import math

import cv2
import numpy as np


@dataclass(frozen=True)
class Movement:
    number: int
    age_ms: int
    # Normalized screen coordinates and residual velocity in viewport units per second.
    x: float
    y: float
    vx: float
    vy: float
    points: int
    expansion: float

    def summary(self) -> list:
        return [self.number, self.age_ms, self.x, self.y, self.vx, self.vy, self.points, self.expansion]


@dataclass(frozen=True)
class Motion:
    camera: tuple[float, float, float] | None = None
    groups: tuple[Movement, ...] = ()


class Trajectories:
    """LK correspondences, forward-backward check, robust background and residual clusters."""

    def __init__(self):
        self.gray: np.ndarray | None = None
        self.last: int | None = None
        self.groups: tuple[Movement, ...] = ()
        self.counter = 0

    def reset(self):
        self.gray, self.last, self.groups = None, None, ()

    def observe(self, bgr: np.ndarray, ms: int) -> Motion:
        previous, last = self.gray, self.last
        gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
        if gray.shape[1] > 384:
            gray = cv2.resize(gray, (384, round(384*gray.shape[0]/gray.shape[1])), interpolation=cv2.INTER_AREA)
        self.gray, self.last = gray, ms
        if previous is None or last is None or gray.shape != previous.shape or not 0 < ms-last <= 180:
            self.groups = ()
            return Motion()
        reading = self._estimate(previous, gray, ms-last)
        self.groups = reading.groups
        return reading

    def _estimate(self, previous, gray, dt: int) -> Motion:
        points = cv2.goodFeaturesToTrack(previous, 220, .012, 5, blockSize=5)
        if points is None or len(points) < 12:
            return Motion()
        params = dict(winSize=(15, 15), maxLevel=2, criteria=(cv2.TERM_CRITERIA_COUNT | cv2.TERM_CRITERIA_EPS, 12, .03))
        tracked, valid, _ = cv2.calcOpticalFlowPyrLK(previous, gray, points, None, **params)
        back, checked, _ = cv2.calcOpticalFlowPyrLK(gray, previous, tracked, None, **params)
        size = np.array(gray.shape[::-1], dtype=np.float32)
        before, after = points[:, 0], tracked[:, 0]
        ok = ((valid[:, 0] != 0) & (checked[:, 0] != 0)
              & (np.linalg.norm(back[:, 0]-before, axis=1) < 1.4)
              & (after >= 0).all(axis=1) & (after < size).all(axis=1))
        a, b = before[ok], after[ok]
        if len(a) < 12:
            return Motion()
        transform, inliers = cv2.estimateAffinePartial2D(a, b, method=cv2.RANSAC,
                                                        ransacReprojThreshold=2., maxIters=100)
        if transform is None or inliers.sum() < max(10, len(a)*.42):
            return Motion()
        support = a[inliers[:, 0] != 0]
        if np.any(np.ptp(support, axis=0) < size*.4):
            return Motion()
        scale = math.hypot(*transform[0, :2])
        if not .8 <= scale <= 1.25:
            return Motion()
        camera = (size*.5 @ transform[:, :2].T + transform[:, 2] - size*.5)/size
        residual = b - (a @ transform[:, :2].T + transform[:, 2])
        dynamic = np.linalg.norm(residual, axis=1) > 2.2
        tracks = self._group(a[dynamic], b[dynamic], residual[dynamic], dt, size, scale)
        return Motion((round(float(camera[0]), 4), round(float(camera[1]), 4), round(scale, 4)), tracks)

    def _group(self, a, b, residual, dt, size, scale) -> tuple[Movement, ...]:
        if len(a) < 3:
            return ()
        # Dilate only the sparse correspondences, never the whole source image.
        grid = np.zeros((int(size[1])//4+1, int(size[0])//4+1), np.uint8)
        xs, ys = (b/4).astype(int).T
        grid[ys, xs] = 1
        _, regions = cv2.connectedComponents(cv2.dilate(grid, np.ones((5, 5), np.uint8)))
        labels = regions[ys, xs]
        groups, available = [], list(self.groups)
        for label, count in sorted(enumerate(np.bincount(labels)), key=lambda x: -x[1]):
            if count < 3 or len(groups) == 6:
                break
            part = labels == label
            delta = np.median(residual[part], axis=0)
            if np.linalg.norm(delta) < 2.:
                continue
            src, dst = a[part], b[part]
            start, end = np.mean(src, axis=0)/size, np.mean(dst, axis=0)/size
            velocity = delta/size*(1000/dt)
            spread = float(np.linalg.norm(np.std(src, axis=0)))
            ratio = float(np.linalg.norm(np.std(dst, axis=0)))/(spread*scale) if spread >= 3 else 1.
            match = min(available, key=lambda g: math.dist(start, (g.x, g.y)), default=None)
            if match and math.dist(start, (match.x, match.y)) < .085:
                available.remove(match)
                number, age = match.number, match.age_ms + dt
            else:
                self.counter += 1
                number, age = self.counter, dt
            x, y, vx, vy = (round(float(v), 3) for v in (*end, *velocity))
            groups.append(Movement(number, age, x, y, vx, vy, int(count), round(ratio, 3)))
        return tuple(groups)
