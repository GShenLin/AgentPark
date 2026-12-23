"""Closed visual vocabulary for grounded object examples and temporal predictions. No actions."""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from math import dist, hypot, sqrt
from typing import Literal

import cv2
import numpy as np
from pydantic import Field, model_validator

from .policy import Contract
from .resource_signal import Loss
from .temporal_pattern import SequenceBank, Template, TransitionFeatures, TransitionFrame, TransitionReader, hue_mask
from .trajectory import Motion


class Rectangle(Contract):
    """Thousandths of the replay viewport, not window or device coordinates."""
    left: int = Field(ge=0, lt=1000)
    top: int = Field(ge=0, lt=1000)
    right: int = Field(gt=0, le=1000)
    bottom: int = Field(gt=0, le=1000)

    @model_validator(mode='after')
    def valid(self):
        if self.left >= self.right or self.top >= self.bottom:
            raise ValueError('A visual example must have positive area.')
        return self

    def slice(self, shape):
        height, width = shape[:2]
        return (slice(round(self.top*height/1000), round(self.bottom*height/1000)),
                slice(round(self.left*width/1000), round(self.right*width/1000)))

    def contains(self, x: float, y: float):
        return self.left <= x*1000 <= self.right and self.top <= y*1000 <= self.bottom


class Design(Contract):
    subject: str = Field(min_length=1, max_length=48)
    method: Literal['color_cluster', 'pose', 'rush', 'sweep', 'lift', 'resource_loss']
    example: int = Field(ge=0, description='Shown frame with visible precursor. For resource_loss use the FIRST drop.')
    contact: int = Field(ge=0, description='Shown later impact frame. For resource_loss this is the SECOND drop.')
    object_box: Rectangle | None = Field(description='Tight object box on example, null for resource_loss.')
    search: Rectangle | None = Field(description='Where this can occur, allow movement. Null means whole viewport.')
    hue: int | None = Field(ge=0, lt=360, description='Degrees, required only for color_cluster.')
    prediction: str = Field(min_length=1, max_length=120)

    @model_validator(mode='after')
    def valid(self):
        if (self.method == 'color_cluster') != (self.hue is not None):
            raise ValueError('Only color_cluster takes a hue.')
        if (self.method == 'resource_loss') != (self.object_box is None):
            raise ValueError('Every visible object needs a box. Resource losses have no box.')
        if self.example >= self.contact:
            raise ValueError('The prediction must precede contact.')
        return self


@dataclass(frozen=True)
class ObjectSignal:
    score: float
    center: tuple[float, float] | None = None
    size: float = 0.
    velocity: tuple[float, float] | None = None
    age_ms: int = 0
    growth: float | None = None


@dataclass(frozen=True)
class Pattern:
    design: Design
    template: np.ndarray | None = None
    color_floor: tuple[int, int] | None = None
    transition: Template | None = None

    @classmethod
    def ground(cls, design: Design, bgr: np.ndarray) -> Pattern:
        if design.object_box is None:
            return cls(design)
        patch = bgr[design.object_box.slice(bgr.shape)]
        if min(patch.shape[:2]) < 5:
            raise ValueError('Example too small to resolve.')
        if design.method == 'pose':
            gray = cv2.cvtColor(patch, cv2.COLOR_BGR2GRAY)
            if gray.std() < 10:
                raise ValueError('Example does not contain enough contrast.')
            return cls(design, template=gray)
        if design.method == 'color_cluster':
            hsv = cv2.cvtColor(patch, cv2.COLOR_BGR2HSV)
            target = hue_mask(hsv, design.hue)
            vivid = hsv[target & (hsv[:, :, 1] >= 80)]
            if len(vivid) < max(10, patch.shape[0]*patch.shape[1]*.01):
                raise ValueError('Selected hue is not supported by the object example.')
            saturation, value = np.percentile(vivid[:, 1:], (45, 70), axis=0).diagonal()
            return cls(design, color_floor=(int(saturation), int(value)))
        return cls(design)



class FrameView:
    """Per-frame lazy cache shared across ObjectReaders evaluating the exact same BGR frame."""

    def __init__(self, bgr: np.ndarray | None, ms: int, motion: Motion, *,
                 sequences: SequenceBank | None = None,
                 share_gray: bool = False, share_hsv: bool = False):
        self.bgr = bgr
        self.ms = ms
        self.motion = motion
        self.sequences = sequences
        self.share_gray = share_gray
        self.share_hsv = share_hsv
        self._gray: np.ndarray | None = None
        self._hsv: np.ndarray | None = None
        self._transition_frame: TransitionFrame | None = None
        self._transition_features: dict[int | None, TransitionFeatures | None] = {}

    def gray(self) -> np.ndarray:
        if self._gray is None:
            self._gray = cv2.cvtColor(self.bgr, cv2.COLOR_BGR2GRAY)
        return self._gray

    def hsv(self) -> np.ndarray:
        if self._hsv is None:
            self._hsv = cv2.cvtColor(self.bgr, cv2.COLOR_BGR2HSV)
        return self._hsv

    def transition_frame(self) -> TransitionFrame:
        if self._transition_frame is None:
            self._transition_frame = TransitionFrame(self.bgr)
        return self._transition_frame

    def transition_features(self, hue: int | None) -> TransitionFeatures | None:
        if hue not in self._transition_features:
            if self.sequences is None:
                return None
            self._transition_features[hue] = self.sequences.push(
                self.transition_frame(), self.ms, self.motion, hue,
            )
        return self._transition_features[hue]


class ObjectReader:
    """Replay and live inference use exactly the same causal history and spatial filters."""

    def __init__(self, pattern: Pattern):
        self.pattern = pattern
        self.transition = TransitionReader(pattern.design, pattern.transition) if pattern.transition else None
        self.history: deque[tuple[int, ObjectSignal]] = deque(maxlen=8)

    def reset(self):
        self.history.clear()
        if self.transition:
            self.transition.reset()

    def observe(self, bgr, ms: int, motion: Motion, loss: Loss | None, *,
                view: FrameView | None = None) -> ObjectSignal:
        spec = self.pattern.design
        if self.transition:
            if view is not None and view.sequences is not None:
                features = view.transition_features(spec.hue)
                plane_shape = view.transition_frame().plane(spec.hue).shape
                match = self.transition.observe_features(features, ms=ms, shape=plane_shape)
            else:
                match = self.transition.observe(bgr, ms, motion)
            if match is None:
                return ObjectSignal(0.)
            return ObjectSignal(match.score, match.center, match.size, age_ms=match.age_ms)
        if spec.method == 'resource_loss':
            return ObjectSignal(loss.amount if loss and loss.decline_from is None and loss.after > 0 else 0.)
        if spec.method in ('rush', 'sweep', 'lift'):
            return self._movement(motion)
        if self.history and not 0 < ms-self.history[-1][0] <= 180:
            self.reset()
        obj = self._appearance(bgr, view=view)
        if obj.center is None:
            self.reset()
            return obj
        if self.history and dist(self.history[-1][1].center, obj.center) > max(.08, obj.size*1.5):
            self.reset()
        self.history.append((ms, obj))
        start, first = self.history[0]
        if start == ms:
            return obj
        dt = (ms-start)/1000.
        velocity = tuple(round((x-y)/dt, 3) for x, y in zip(obj.center, first.center, strict=True))
        growth = round(obj.size/first.size, 3)
        return ObjectSignal(obj.score, obj.center, obj.size, velocity, ms-start, growth)

    def _movement(self, motion):
        spec = self.pattern.design
        best = ObjectSignal(0.)
        for group in motion.groups:
            if spec.search and not spec.search.contains(group.x, group.y):
                continue
            if spec.method == 'rush':
                score = hypot(group.vx, group.vy)*max(0., group.expansion-1.)
            elif spec.method == 'sweep':
                score = abs(group.vx)
            else:
                score = -group.vy
            if score > best.score:
                best = ObjectSignal(score, (group.x, group.y), velocity=(group.vx, group.vy),
                                    age_ms=group.age_ms, growth=group.expansion)
        return best

    def _appearance(self, bgr: np.ndarray, *, view: FrameView | None = None) -> ObjectSignal:
        spec = self.pattern.design
        h, w = bgr.shape[:2]
        sy, sx = spec.search.slice(bgr.shape) if spec.search else (slice(0, h), slice(0, w))
        roi = bgr[sy, sx]
        if roi.size == 0:
            return ObjectSignal(0.)
        if spec.method == 'pose':
            patch = self.pattern.template
            ph, pw = patch.shape
            if ph > roi.shape[0] or pw > roi.shape[1]:
                return ObjectSignal(0.)
            gray = view.gray()[sy, sx] if (view is not None and view.share_gray) else cv2.cvtColor(roi, cv2.COLOR_BGR2GRAY)
            _, peak, _, (x, y) = cv2.minMaxLoc(cv2.matchTemplate(gray, patch, cv2.TM_CCOEFF_NORMED))
            x, y, size, score = x+pw*.5, y+ph*.5, sqrt(pw*ph/(w*h)), float(peak)
        else:
            hsv = view.hsv()[sy, sx] if (view is not None and view.share_hsv) else cv2.cvtColor(roi, cv2.COLOR_BGR2HSV)
            saturation, value = self.pattern.color_floor
            mask = hue_mask(hsv, spec.hue) & (hsv[:, :, 1] >= saturation) & (hsv[:, :, 2] >= value)
            if not mask.any():
                return ObjectSignal(0.)
            n, labels, stats, centers = cv2.connectedComponentsWithStats(
                cv2.dilate(mask.view(np.uint8), np.ones((5, 5), np.uint8)))
            areas = np.bincount(labels[mask], minlength=n)
            # Score compact concentrations, discount long isolated strokes and diffuse particles.
            widths, heights = stats[1:, 2], stats[1:, 3]
            density = areas[1:]/(widths*heights)
            aspect = np.minimum(widths, heights)/np.maximum(widths, heights)
            weights = areas[1:]*np.sqrt(density*aspect)
            i = int(np.argmax(weights))
            x, y = centers[i+1]
            size, score = sqrt(areas[i+1]/(w*h)), float(weights[i])/(w*h)
        center = round(float((sx.start+x)/w), 4), round(float((sy.start+y)/h), 4)
        return ObjectSignal(score, center, round(size, 5))
