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


def _resize_256(bgr: np.ndarray) -> np.ndarray:
    h, w = bgr.shape[:2]
    if w > 256:
        return cv2.resize(bgr, (256, max(1, round(256*h/w))), interpolation=cv2.INTER_AREA)
    return bgr


def _plane(bgr: np.ndarray, hue: int | None, *, hsv: np.ndarray | None = None) -> np.ndarray:
    if hue is None:
        bgr = _resize_256(bgr)
        values = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY).astype(np.float32)/255.
    else:
        if hsv is None:
            bgr = _resize_256(bgr)
            hsv = cv2.cvtColor(bgr, cv2.COLOR_BGR2HSV)
        # Chroma at the demonstrated hue. White highlights and dark backgrounds contribute little.
        values = hue_mask(hsv, hue)*(hsv[:, :, 1].astype(np.float32)/255.)*(hsv[:, :, 2]/np.float32(255.))
    return cv2.GaussianBlur(values, (3, 3), 0)


class TransitionFrame:
    """Lazy per-frame 256-wide resize, HSV conversion, and blurred hue planes shared across readers."""

    def __init__(self, bgr: np.ndarray):
        self._bgr = bgr
        self._bgr256: np.ndarray | None = None
        self._hsv256: np.ndarray | None = None
        self._planes: dict[int | None, np.ndarray] = {}

    def bgr256(self) -> np.ndarray:
        if self._bgr256 is None:
            self._bgr256 = _resize_256(self._bgr)
        return self._bgr256

    def hsv256(self) -> np.ndarray:
        if self._hsv256 is None:
            self._hsv256 = cv2.cvtColor(self.bgr256(), cv2.COLOR_BGR2HSV)
        return self._hsv256

    def plane(self, hue: int | None) -> np.ndarray:
        plane = self._planes.get(hue)
        if plane is None:
            if hue is None:
                plane = _plane(self.bgr256(), None)
            else:
                plane = _plane(self.bgr256(), hue, hsv=self.hsv256())
            self._planes[hue] = plane
        return plane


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

    def push(self, bgr: np.ndarray, ms: int, motion: Motion, *, plane: np.ndarray | None = None) -> Features | None:
        now = _plane(bgr, self.hue) if plane is None else plane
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


def _squared_integral(field: np.ndarray) -> np.ndarray:
    squares = field*field
    if squares.ndim == 3:
        squares = squares[:, :, 0]+squares[:, :, 1]
    return cv2.integral(squares, sdepth=cv2.CV_64F)


class TransitionFeatures:
    """Three-frame temporal features with lazily cached squared-energy integral maps."""

    def __init__(self, features: Features):
        self.features = features
        self._change_integral: np.ndarray | None = None
        self._appearance_integral: np.ndarray | None = None

    @property
    def appearance(self) -> np.ndarray:
        return self.features.appearance

    @property
    def change(self) -> np.ndarray:
        return self.features.change

    @property
    def age_ms(self) -> int:
        return self.features.age_ms

    def change_integral(self) -> np.ndarray:
        if self._change_integral is None:
            self._change_integral = _squared_integral(self.features.change)
        return self._change_integral

    def appearance_integral(self) -> np.ndarray:
        if self._appearance_integral is None:
            self._appearance_integral = _squared_integral(self.features.appearance)
        return self._appearance_integral


class SequenceBank:
    """Share one causal plane Sequence per distinct hue across multiple TransitionReaders."""

    def __init__(self):
        self._sequences: dict[int | None, Sequence] = {}

    def reset(self):
        for seq in self._sequences.values():
            seq.reset()

    def prune(self, active_hues: Iterable[int | None]):
        keep = set(active_hues)
        for hue in tuple(self._sequences):
            if hue not in keep:
                del self._sequences[hue]

    def snapshot_history(self, hue: int | None) -> tuple[tuple[int, np.ndarray], ...]:
        seq = self._sequences.get(hue)
        return tuple((t, p.copy()) for t, p in seq.history) if seq else ()

    def seed_history(self, hue: int | None, history: Iterable[tuple[int, np.ndarray]]) -> None:
        items = tuple((t, p.copy()) for t, p in history)
        if not items:
            return
        seq = self._sequences.get(hue)
        if seq is None:
            seq = Sequence(hue)
            self._sequences[hue] = seq
        if not seq.history or seq.history[-1][0] < items[-1][0]:
            seq.history = deque(items[-2:], maxlen=2)

    def push(self, frame: TransitionFrame, ms: int, motion: Motion, hue: int | None) -> TransitionFeatures | None:
        seq = self._sequences.get(hue)
        if seq is None:
            seq = Sequence(hue)
            self._sequences[hue] = seq
        triple = seq.push(frame.bgr256(), ms, motion, plane=frame.plane(hue))
        return TransitionFeatures(triple) if triple is not None else None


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


def _energy_map_integral(field: np.ndarray, patch: np.ndarray, patch_norm_sq: float,
                         integral: np.ndarray, *, min_beat: float = 0.) -> np.ndarray | None:
    """Exact 2<x,y> / (||x||² + ||y||²) using a precomputed squared-energy integral image."""
    h, w = patch.shape[:2]
    energy = np.maximum(integral[h:, w:]+integral[:-h, :-w]-integral[:-h, w:]-integral[h:, :-w], 0.)
    e_min, e_max, _, _ = cv2.minMaxLoc(energy)
    if e_max <= 0.:
        return None
    if min_beat > 0.:
        # Exact Cauchy-Schwarz upper bound: 2<x,y>/(E+P) <= 2*sqrt(E*P)/(E+P), unimodal with peak at E=P.
        if e_max < patch_norm_sq and (2.*sqrt(e_max*patch_norm_sq)/(e_max+patch_norm_sq)) <= min_beat:
            return None
        if e_min > patch_norm_sq and (2.*sqrt(e_min*patch_norm_sq)/(e_min+patch_norm_sq)) <= min_beat:
            return None
    dot = cv2.matchTemplate(field, patch, cv2.TM_CCORR)
    return 2.*dot/(energy+patch_norm_sq)


def _energy_map(field: np.ndarray, patch: np.ndarray) -> np.ndarray:
    """2<x,y> / (||x||² + ||y||²) over a sliding box. Signed change and magnitude must agree."""
    h, w = patch.shape[:2]
    integral = _squared_integral(field)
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
        self._seen_frames = 0
        self._last_ms: int | None = None
        self._last_shape: tuple[int, int] | None = None
        self.templates = [template]
        for scale in (sqrt(.5), sqrt(2.)):
            h, w = (round(d*scale) for d in template.appearance.shape)
            if min(h, w) >= 4:
                image = cv2.resize(template.appearance, (w, h))
                delta = cv2.resize(template.change, (w, h))
                if np.any(delta) and np.any(image):
                    self.templates.append(Template(image, delta))
        self._scaled = tuple(
            (patch, float(cv2.norm(patch.appearance, cv2.NORM_L2SQR)), float(cv2.norm(patch.change, cv2.NORM_L2SQR)))
            for patch in self.templates
        )

    def reset(self):
        self.sequence.reset()
        self._seen_frames = 0
        self._last_ms = None
        self._last_shape = None

    def _record_participation(self, ms: int, shape: tuple[int, int]) -> bool:
        if self._last_ms is not None and (self._last_shape != shape or not 0 < ms-self._last_ms <= 180):
            self._seen_frames = 0
        self._last_ms = ms
        self._last_shape = shape
        self._seen_frames = min(3, self._seen_frames + 1)
        return self._seen_frames >= 3

    def observe_features(self, features: TransitionFeatures | None, *,
                         ms: int | None = None, shape: tuple[int, int] | None = None) -> Match | None:
        if ms is not None:
            plane_shape = shape if shape is not None else (features.appearance.shape if features is not None else None)
            if plane_shape is None or not self._record_participation(ms, plane_shape):
                return None
        if features is None:
            return None
        h, w = features.appearance.shape
        search = self.design.search
        sy, sx = search.slice((h, w)) if search else (slice(0, h), slice(0, w))
        image, change = features.appearance[sy, sx], features.change[sy, sx]
        ci = features.change_integral()[sy.start:sy.stop+1, sx.start:sx.stop+1]
        ai = (features.appearance_integral()[sy.start:sy.stop+1, sx.start:sx.stop+1]
              if self.design.hue is not None else None)
        best = None
        for patch, app_norm_sq, ch_norm_sq in self._scaled:
            ph, pw = patch.appearance.shape
            if ph > image.shape[0] or pw > image.shape[1]:
                continue
            best_score = best.score if best is not None else 0.
            if self.design.hue is None:
                appearance = cv2.matchTemplate(image, patch.appearance, cv2.TM_CCOEFF_NORMED)
            else:
                appearance = _energy_map_integral(image, patch.appearance, app_norm_sq, ai, min_beat=best_score)
                if appearance is None:
                    continue
            if cv2.minMaxLoc(appearance)[1] <= best_score:
                continue
            change_scores = _energy_map_integral(change, patch.change, ch_norm_sq, ci, min_beat=best_score)
            if change_scores is None:
                continue
            scores = np.minimum(appearance, change_scores)
            _, value, _, (x, y) = cv2.minMaxLoc(scores)
            if value > best_score:
                center = round((sx.start+x+pw*.5)/w, 4), round((sy.start+y+ph*.5)/h, 4)
                best = Match(min(value, 1.), center, round(sqrt(pw*ph/(w*h)), 5), features.age_ms)
        return best

    def observe(self, bgr: np.ndarray, ms: int, motion: Motion) -> Match | None:
        triple = self.sequence.push(bgr, ms, motion)
        plane_shape = self.sequence.history[-1][1].shape if self.sequence.history else None
        if plane_shape is not None:
            self._record_participation(ms, plane_shape)
        if triple is None:
            return None
        return self.observe_features(TransitionFeatures(triple))
