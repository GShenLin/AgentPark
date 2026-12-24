"""Session-local, image-space measurement from actual straight motion."""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass

import cv2
import numpy as np


@dataclass(frozen=True)
class Flow:
    left: tuple[float, float]
    right: tuple[float, float]
    expansion: float
    center_x: float | None
    tracks: int


def measure(before, after, dt: float) -> Flow | None:
    """Bidirectionally verified static-scene tracks. Units are viewport fractions/sec."""
    if not .05 <= dt <= .2 or before.shape != after.shape:
        return None
    h, w = before.shape
    mask = np.zeros_like(before)
    # Leave out the HUD and the near center where an animated avatar often dominates.
    mask[h//6:4*h//5, w//20:19*w//20] = 255
    mask[h//3:, w//4:3*w//4] = 0
    pts = cv2.goodFeaturesToTrack(before, 240, .006, 6, mask=mask, blockSize=5)
    if pts is None:
        return None
    params = dict(winSize=(21, 21), maxLevel=3)
    nxt, ok, _ = cv2.calcOpticalFlowPyrLK(before, after, pts, None, **params)
    back, valid, _ = cv2.calcOpticalFlowPyrLK(after, before, nxt, None, **params)
    keep = (ok & valid).ravel().astype(bool) & (np.linalg.norm(back-pts, axis=2).ravel() < 1.)
    pos = pts[keep, 0] / (w, h)
    velocity = (nxt[keep, 0] - pts[keep, 0]) / (w, h) / dt
    sides = (pos[:, 0] < .35, pos[:, 0] > .65)
    if any(idx.sum() < 8 for idx in sides):
        return None
    left, right = [np.median(velocity[idx], axis=0) for idx in sides]
    a, b = [np.median(pos[idx, 0]) for idx in sides]
    slope = (right[0]-left[0]) / (b-a)
    # Apparent zero of lateral flow, not a world heading or camera pose.
    center = float(a-left[0]/slope) if left[0] < 0 < right[0] else None
    return Flow(tuple(left.tolist()), tuple(right.tolist()), float(slope), center, len(pos))


class ForwardCalibration:
    def __init__(self):
        self.idle = deque(maxlen=12)
        self.samples = deque(maxlen=5)
        self.previous = self.profile = None
        self.attempts = 0

    def reset_run(self):
        self.previous = None
        self.samples.clear()

    def observe(self, image, at, frame, epoch, key):
        """key=None measures the pre-action noise floor. Never combine separate holds."""
        gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
        previous = self.previous
        self.previous = gray, at, epoch, key
        if previous is None or previous[2:] != (epoch, key):
            self.samples.clear()
            return
        flow = measure(previous[0], gray, at-previous[1])
        if flow is None:
            self.samples.clear()
            return
        if key is None:
            self.idle.append(max(abs(flow.left[0]), abs(flow.right[0])))
            return
        self.attempts += 1
        noise = float(np.median(self.idle)) if self.idle else None
        threshold = max(1/gray.shape[1]/(at-previous[1]), 3*noise if noise is not None else 0.)
        if flow.center_x is None or min(-flow.left[0], flow.right[0]) < threshold:
            self.samples.clear()
            return
        self.samples.append(flow)
        if len(self.samples) < 3:
            return
        centers = [s.center_x for s in self.samples]
        if np.ptp(centers) > .18:
            return
        self.profile = dict(control=key, frame=frame, pairs=len(self.samples),
                            units='viewport fractions/s, x right y down',
                            idle_noise=noise, axis_x=round(float(np.median(centers)), 3),
                            left=np.median([s.left for s in self.samples], axis=0).round(3).tolist(),
                            right=np.median([s.right for s in self.samples], axis=0).round(3).tolist(),
                            expansion=round(float(np.median([s.expansion for s in self.samples])), 3),
                            min_tracks=min(s.tracks for s in self.samples))
