"""Learn a causal, localized change in appearance from a short viewport sequence."""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from math import sqrt
from typing import TYPE_CHECKING, Iterable

import cv2
import numpy as np

from .trajectory import Motion

if TYPE_CHECKING:
    from .visual_pattern import Design


def hue_mask(hsv: np.ndarray, hue: int) -> np.ndarray:
    delta = np.abs(hsv[:, :, 0].astype(np.int16)*2 - hue)
    return np.minimum(delta, 360-delta) <= 18


def _plane(bgr: np.ndarray, hue: int | None) -> np.ndarray:
    h, w = bgr.shape[:2]
    if w > 256:
        bgr = cv2.resize(bgr, (256, max(1, round(256*h/w))), interpolation=cv2.INTER_AREA)
    if hue is None:
        values = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY).astype(np.float32)/255.
    else:
        hsv = cv2.cvtColor(bgr, cv2.COLOR_BGR2HSV)
        # Chroma at the demonstrated hue. White highlights and dark backgrounds contribute little.
        values = hue_mask(hsv, hue)*(hsv[:, :, 1].astype(np.float32)/255.)*(hsv[:, :, 2]/np.float32(255.))
    return cv2.GaussianBlur(values, (3, 3), 0)


def _align(plane: np.ndarray, camera: tuple[float, float, float]) -> np.ndarray:
    dx, dy, scale = camera
    h, w = plane.shape
    transform = np.float32([[scale, 0., w*(dx+(1.-scale)/2)],
                            [0., scale, h*(dy+(1.-scale)/2)]])
    return cv2.warpAffine(plane, transform, (w, h), borderMode=cv2.BORDER_REPLICATE)


@dataclass(frozen=True)
class Features:
    appearance: np.ndarray
    change: np.ndarray
    age_ms: int


class Sequence:
    """Register older planes to the current view before computing ordered signed changes."""

    def __init__(self, hue: int | None):
        self.hue = hue
        self.history: deque[tuple[int, np.ndarray]] = deque(maxlen=2)

    def reset(self):
        self.history.clear()

    def push(self, bgr: np.ndarray, ms: int, motion: Motion) -> Features | None:
        now = _plane(bgr, self.hue)
        if self.history:
            last, previous = self.history[-1]
            if previous.shape != now.shape or not 0 < ms-last <= 180:
                self.reset()
        if motion.camera and self.history:
            self.history = deque(((t, _align(p, motion.camera)) for t, p in self.history), maxlen=2)
        out = None
        if len(self.history) == 2:
            (start, first), (_, second) = self.history
            out = Features(now, cv2.merge((second-first, now-second)), ms-start)
        self.history.append((ms, now))
        return out


@dataclass(frozen=True)
class Template:
    appearance: np.ndarray
    change: np.ndarray

    @classmethod
    def learn(cls, design: Design, frames: Iterable[tuple[np.ndarray, int, Motion]]) -> Template | None:
        sequence = Sequence(design.hue)
        triple = None
        for bgr, ms, motion in frames:
            triple = sequence.push(bgr, ms, motion)
        if triple is None:
            return None
        roi = design.object_box.slice(triple.appearance.shape)
        image, delta = triple.appearance[roi], triple.change[roi]
        if min(image.shape) < 4 or not np.any(image):
            return None
        # Reject sub-quantization changes. One static pose is not a temporal demonstration.
        if cv2.norm(delta) < sqrt(delta.size)/255.:
            return None
        if design.hue is None and image.std() < 1./255.:
            return None
        return cls(image.copy(), delta.copy())


def _energy_map(field: np.ndarray, patch: np.ndarray) -> np.ndarray:
    """2<x,y> / (||x||² + ||y||²) over a sliding box. Signed change and magnitude must agree."""
    h, w = patch.shape[:2]
    squares = field*field
    if squares.ndim == 3:
        squares = squares[:, :, 0]+squares[:, :, 1]
    integral = cv2.integral(squares, sdepth=cv2.CV_64F)
    energy = integral[h:, w:]+integral[:-h, :-w]-integral[:-h, w:]-integral[h:, :-w]
    dot = cv2.matchTemplate(field, patch, cv2.TM_CCORR)
    return 2.*dot/(np.maximum(energy, 0.)+cv2.norm(patch, cv2.NORM_L2SQR))


@dataclass(frozen=True)
class Match:
    score: float
    center: tuple[float, float]
    size: float
    age_ms: int


class TransitionReader:
    def __init__(self, design: Design, template: Template):
        self.design = design
        self.sequence = Sequence(design.hue)
        self.templates = [template]
        for scale in (sqrt(.5), sqrt(2.)):
            h, w = (round(d*scale) for d in template.appearance.shape)
            if min(h, w) >= 4:
                image = cv2.resize(template.appearance, (w, h))
                delta = cv2.resize(template.change, (w, h))
                if np.any(delta) and np.any(image):
                    self.templates.append(Template(image, delta))

    def reset(self):
        self.sequence.reset()

    def observe(self, bgr: np.ndarray, ms: int, motion: Motion) -> Match | None:
        triple = self.sequence.push(bgr, ms, motion)
        if triple is None:
            return None
        h, w = triple.appearance.shape
        search = self.design.search
        sy, sx = search.slice((h, w)) if search else (slice(0, h), slice(0, w))
        image, change = triple.appearance[sy, sx], triple.change[sy, sx]
        best = None
        for patch in self.templates:
            ph, pw = patch.appearance.shape
            if ph > image.shape[0] or pw > image.shape[1]:
                continue
            if self.design.hue is None:
                appearance = cv2.matchTemplate(image, patch.appearance, cv2.TM_CCOEFF_NORMED)
            else:
                appearance = _energy_map(image, patch.appearance)
            scores = np.minimum(appearance, _energy_map(change, patch.change))
            _, value, _, (x, y) = cv2.minMaxLoc(scores)
            if value > 0. and (best is None or value > best.score):
                center = round((sx.start+x+pw*.5)/w, 4), round((sy.start+y+ph*.5)/h, 4)
                best = Match(min(value, 1.), center, round(sqrt(pw*ph/(w*h)), 5), triple.age_ms)
        return best
