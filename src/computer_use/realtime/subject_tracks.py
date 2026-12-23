"""Short-lived visual subjects with camera compensation and local appearance matching."""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from math import dist, hypot, isfinite

import cv2
import numpy as np

PATCH_WIDTH = 256
PATCH_SIDES = (48, 96)


@dataclass(frozen=True)
class Subject:
    number: int
    x: float
    y: float
    age_ms: int
    speed: float
    acceleration: float
    expansion: float
    phase: str
    # Aligned local contrast, one small and one contextual field of view.
    views: bytes

    def summary(self):
        return [self.number, self.x, self.y, self.age_ms, self.speed, self.acceleration,
                self.expansion, self.phase]


@dataclass
class Track:
    number: int
    first: int
    last: int
    x: float
    y: float
    vx: float
    vy: float
    appearance: np.ndarray
    texture: np.ndarray
    last_motion: int
    speeds: deque = field(default_factory=lambda: deque(maxlen=12))


def patch_frame_shape(shape) -> tuple[int, int] | None:
    """Return the `(h, w)` working frame shape used by `Subjects.observe` for `patch`."""
    if not shape or len(shape) < 2 or shape[0] <= 0 or shape[1] <= 0:
        return None
    return round(PATCH_WIDTH * shape[0] / shape[1]), PATCH_WIDTH


def patch_valid_mask(x: float, y: float, shape: tuple[int, int], side: int) -> np.ndarray | None:
    """Return 10x10 mask of cells strictly inside `shape`, or None if all 100 cells are in-bounds."""
    h, w = shape
    if h <= 0 or w <= 0 or side <= 0 or not (isfinite(x) and isfinite(y)):
        return np.zeros((10, 10), dtype=bool)
    cx, cy = float(w * x), float(h * y)
    half = (side - 1) * .5
    if cx >= half and cx <= w - 1. - half and cy >= half and cy <= h - 1. - half:
        return None
    xx = cx + np.arange(side, dtype=np.float64) - half
    yy = cy + np.arange(side, dtype=np.float64) - half
    vx = (xx >= 0.) & (xx <= w - 1.)
    vy = (yy >= 0.) & (yy <= h - 1.)
    step = side / 10.
    gx = np.array([vx[int(np.floor(c * step)):int(np.ceil((c + 1) * step))].all() for c in range(10)], dtype=bool)
    gy = np.array([vy[int(np.floor(c * step)):int(np.ceil((c + 1) * step))].all() for c in range(10)], dtype=bool)
    mask = gy[:, None] & gx[None, :]
    return None if mask.all() else mask


def patch(frame, x, y):
    h, w = frame.shape[:2]
    center = (float(w*x), float(h*y))
    region = cv2.getRectSubPix(frame, (96, 96), center)
    gray = cv2.cvtColor(region, cv2.COLOR_BGR2GRAY)
    views = []
    for side in PATCH_SIDES:
        start = (96-side)//2
        small = cv2.resize(gray[start:start+side, start:start+side], (10, 10), interpolation=cv2.INTER_AREA)
        views.append(cv2.addWeighted(small, 2., cv2.GaussianBlur(small, (5, 5), 0), -2., 128.))
    colors = cv2.cvtColor(region[24:72, 24:72], cv2.COLOR_BGR2HSV)
    hist = cv2.calcHist([colors], [0, 1], None, [12, 4], [0, 180, 0, 256])
    return cv2.normalize(hist, hist, 1., 0., cv2.NORM_L1), np.stack(views).tobytes()


class Subjects:
    """IDs are hypotheses, not enemy labels. Never emit a guessed pose during occlusion."""
    def __init__(self):
        self.active = {}
        self.counter = self.associations = self.reacquired = self.longest_ms = 0
        self.last = None

    def reset(self):
        self.active.clear()
        self.last = None

    def observe(self, bgr, motion, ms):
        if self.last is None or not 0 < ms-self.last <= 180:
            self.reset()
        dt = (ms-self.last)/1000 if self.last is not None else 0.
        self.last = ms
        dx, dy, zoom = motion.camera or (0., 0., 1.)
        for key, obj in list(self.active.items()):
            if ms-obj.last > 420:
                del self.active[key]
                continue
            obj.x = .5+(obj.x-.5)*zoom + dx + obj.vx*dt
            obj.y = .5+(obj.y-.5)*zoom + dy + obj.vy*dt
        if not motion.groups and not self.active:
            return ()
        frame = cv2.resize(bgr, (PATCH_WIDTH, round(PATCH_WIDTH*bgr.shape[0]/bgr.shape[1])), interpolation=cv2.INTER_AREA)
        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        h, w = gray.shape
        observations = [(g, *patch(frame, g.x, g.y)) for g in motion.groups]
        candidates = []
        for i, (g, hist, _) in enumerate(observations):
            for obj in self.active.values():
                gap = (ms-obj.last)/1000
                spatial = dist((g.x, g.y), (obj.x, obj.y))
                visual = cv2.compareHist(hist, obj.appearance, cv2.HISTCMP_BHATTACHARYYA)
                if spatial > .085+.30*gap or visual > .6 or (gap > .15 and visual > .38):
                    continue
                change = hypot(g.vx-obj.vx, g.vy-obj.vy)
                candidates.append((spatial+.12*visual+.02*min(1., change), i, obj.number))
        links, used = {}, set()
        for _, i, number in sorted(candidates):
            if number not in used and i not in links:
                links[i] = number
                used.add(number)
        output = []
        for i, (g, hist, views) in enumerate(observations):
            texture = cv2.getRectSubPix(gray, (22, 22), (g.x*w, g.y*h))
            obj = self.active.get(links.get(i))
            speed = hypot(g.vx, g.vy)
            if obj is None:
                self.counter += 1
                obj = Track(self.counter, ms, ms, g.x, g.y, g.vx, g.vy, hist, texture, ms)
                self.active[obj.number] = obj
            else:
                self.associations += 1
                self.reacquired += int(ms-obj.last > 120)
                obj.appearance = .8*obj.appearance+.2*hist
                obj.vx, obj.vy = .55*g.vx+.45*obj.vx, .55*g.vy+.45*obj.vy
                obj.last, obj.x, obj.y = ms, g.x, g.y
                obj.texture, obj.last_motion = texture, ms
            obj.speeds.append((ms, speed))
            age = ms-obj.first
            self.longest_ms = max(self.longest_ms, age)
            start, old = obj.speeds[0]
            accel = (speed-old)*1000/max(1, ms-start)
            phase = 'acquiring'
            if ms-start >= 80:
                peak = max(s for _, s in obj.speeds)
                if speed < .55*peak and accel < 0:
                    phase = 'decelerating'
                elif speed > 1.25*old and accel > 0:
                    phase = 'accelerating'
                else:
                    phase = 'sustained'
            output.append(Subject(obj.number, g.x, g.y, age, round(speed, 3), round(accel, 3),
                                  g.expansion, phase, views))
        # Follow actual local texture between residual motion observations.
        # A stationary or partly obscured attacker can disappear from the flow groups.
        missing = [o for o in self.active.values() if o.last < ms and ms-o.last_motion <= 420]
        for obj in sorted(missing, key=lambda o: -o.last_motion)[:6]:
            if not .03 < obj.x < .97 or not .03 < obj.y < .97 or obj.texture.std() < 6:
                continue
            window = cv2.getRectSubPix(gray, (54, 54), (obj.x*w, obj.y*h))
            scores = cv2.matchTemplate(window, obj.texture, cv2.TM_CCOEFF_NORMED)
            _, score, _, (ix, iy) = cv2.minMaxLoc(scores)
            if score < .68:
                continue
            x, y = obj.x+(ix-16)/w, obj.y+(iy-16)/h
            if not 0 < x < 1 or not 0 < y < 1 or any(dist((x,y),(s.x,s.y)) < .045 for s in output):
                continue
            hist, views = patch(frame, x, y)
            if cv2.compareHist(hist, obj.appearance, cv2.HISTCMP_BHATTACHARYYA) > .4:
                continue
            obj.x, obj.y, obj.last = x, y, ms
            obj.vx *= .5
            obj.vy *= .5
            self.associations += 1
            self.longest_ms = max(self.longest_ms, ms-obj.first)
            output.append(Subject(obj.number, round(x, 4), round(y, 4), ms-obj.first,
                                  round(hypot(obj.vx, obj.vy), 3), 0., zoom, 'texture_track', views))
        return tuple(output)

    def stats(self):
        return dict(created=self.counter, linked=self.associations, reidentified=self.reacquired,
                    longest_observed_span_ms=self.longest_ms)
