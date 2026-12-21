"""Geometric support for visible features shared by maps and perspective views."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Iterator, Protocol

import cv2
import numpy as np

from ..realtime.policy import Box

GRID = 14


class FeatureSet(Protocol):
    @property
    def points(self) -> np.ndarray: ...

    @property
    def descriptors(self) -> np.ndarray: ...

    @property
    def area(self) -> Box: ...


@dataclass(frozen=True, eq=False)
class Alignment:
    matrix: np.ndarray
    inliers: int
    median_error: float
    candidates: int


def grid_cells(points, area):
    relative = (points - [area.x, area.y]) / [area.width, area.height]
    return np.floor(relative * GRID).astype(int)


def _distributed_support(previous, current, source, target) -> bool:
    # Reject a cluster on a cursor, a single icon, or a stationary strip of controls.
    for points, area in ((source, previous.area), (target, current.area)):
        hull = cv2.convexHull(points)
        if cv2.contourArea(hull) < .06 * area.width * area.height:
            return False
        # Controls at opposite edges have a large convex hull but no
        # independent support across the interior of the map.
        cells = grid_cells(points, area)
        interior = cells[((cells > 0) & (cells < GRID-1)).all(axis=1)]
        if len(np.unique(interior, axis=0)) < 8:
            return False
    return True


def alignments(previous: FeatureSet, current: FeatureSet) -> Iterator[Alignment]:
    """Yield successive, spatially distributed layers. Consumers verify their own surface model."""
    if min(len(previous.descriptors), len(current.descriptors)) < 16:
        return
    matches = cv2.BFMatcher(cv2.NORM_HAMMING).knnMatch(previous.descriptors, current.descriptors, k=2)
    pairs = [(a.queryIdx, a.trainIdx) for a, b in matches if a.distance < .75 * b.distance]
    if len(pairs) < 16:
        return
    left, right = np.asarray(pairs).T
    source, target = previous.points[left], current.points[right]
    while len(source) >= 16:
        matrix, mask = cv2.estimateAffinePartial2D(source, target, method=cv2.RANSAC, ransacReprojThreshold=3)
        if matrix is None:
            break
        keep = mask.ravel().astype(bool)
        if keep.sum() < 16:
            break
        if len(set(right[keep])) >= 16 and _distributed_support(previous, current, source[keep], target[keep]):
            residual = source[keep] @ matrix[:, :2].T + matrix[:, 2] - target[keep]
            error = float(np.median(np.linalg.norm(residual, axis=1)))
            yield Alignment(matrix, int(keep.sum()), error, len(pairs))
        source, target, right = source[~keep], target[~keep], right[~keep]
