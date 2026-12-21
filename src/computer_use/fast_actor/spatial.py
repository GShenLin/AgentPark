"""Register actor-identified flat views. Never infer progress or issue a control from a match."""
from __future__ import annotations

import base64
from collections import OrderedDict
from copy import deepcopy
from dataclasses import dataclass, replace
from math import atan2, degrees
from threading import Lock

import cv2
import numpy as np
from pydantic import Field, model_validator

from ..contracts import ComputerUseError
from ..realtime.policy import Box, Contract
from .visual_alignment import GRID, alignments, grid_cells
FEATURES_PER_CELL = 24


class Position(Contract):
    x: int = Field(ge=0)
    y: int = Field(ge=0)


class MapObservation(Contract):
    surface: str = Field(min_length=1, max_length=64, description='Stable label of the same flat map or diagram.')
    marker: Position = Field(description='Current position in this frame in viewport pixels.')
    marker_label: str | None = Field(default=None, min_length=1, max_length=64,
        description='Name a recognizable stop at this position for later map comparisons.')
    heading_tip: Position | None = Field(default=None, description='Tip of a clearly directional marker, in pixels.')
    destination: Position | None = Field(default=None, description='Optional fixed landmark to project across views.')
    destination_label: str | None = Field(default=None, min_length=1, max_length=64,
        description='Name a fixed landmark to remember even when the active goal changes.')
    clear_destination: bool = Field(default=False, description='Forget the old destination when the objective changes.')
    area: Box | None = Field(default=None, description='Static map layer bounds excluding toolbars, in viewport pixels.')

    @model_validator(mode='after')
    def check_destination(self):
        if self.heading_tip == self.marker:
            raise ValueError('The heading tip must be distinct from the position marker.')
        if self.destination_label is not None and self.destination is None:
            raise ValueError('A destination label requires its location.')
        if self.marker_label and self.marker_label == self.destination_label and self.marker != self.destination:
            raise ValueError('A map label cannot refer to two positions in one observation.')
        if self.clear_destination and self.destination is not None:
            raise ValueError('Set or forget the map destination, not both.')
        return self


def _distributed_features(points, keys, area):
    # A handful of high-contrast, fixed toolbar labels can yield more matches
    # than the entire panning layer. Distribute the descriptor budget spatially.
    cells = grid_cells(points, area) @ [1, GRID]
    counts = np.zeros(GRID*GRID, dtype=int)
    chosen = []
    for index in np.argsort([-key.response for key in keys], kind='stable'):
        cell = cells[index]
        if counts[cell] < FEATURES_PER_CELL:
            counts[cell] += 1
            chosen.append(index)
    return chosen


@dataclass(frozen=True)
class MapFeatures:
    marker: np.ndarray
    destination: np.ndarray | None
    points: np.ndarray
    descriptors: np.ndarray
    area: Box
    signature: np.ndarray
    landmarks: tuple[tuple[str, np.ndarray], ...] = ()
    visits: tuple[tuple[str | None, np.ndarray], ...] = ()
    destination_label: str | None = None

    def itinerary(self) -> list[dict]:
        """Every stop in one coordinate system, even after scrolling, rotation or zoom."""
        result = []
        for label, point in self.visits:
            stop = dict(place=label, relative_xy=_pixels(point - self.marker))
            if self.destination is not None:
                stop['distance_px'] = round(float(np.linalg.norm(point - self.destination)), 1)
            result.append(stop)
        return result

    @classmethod
    def extract(cls, observation: MapObservation, image: str):
        data = np.frombuffer(base64.b64decode(image, validate=True), np.uint8)
        gray = cv2.imdecode(data, cv2.IMREAD_GRAYSCALE)
        if gray is None:
            raise ComputerUseError('Invalid map observation.')
        height, width = gray.shape
        area = observation.area or Box(x=0, y=0, width=width, height=height)
        area.check(width, height)

        def point(p):
            if not area.contains(p.x, p.y):
                raise ComputerUseError('Map position outside the specified area.')
            return np.array([p.x, p.y], dtype=np.float64)

        marker = point(observation.marker)
        if observation.heading_tip is not None:
            point(observation.heading_tip)
        target = point(observation.destination) if observation.destination else None
        # Retain feature descriptors and a half-resolution band-pass signature
        # of the declared map area. No original screenshot or image bytes.
        orb = cv2.ORB_create(nfeatures=7200, fastThreshold=10)
        keys, desc = orb.detectAndCompute(area.crop(gray), None)
        if desc is None or len(keys) < 16:
            return None
        points = np.float32([k.pt for k in keys]) + np.float32([area.x, area.y])
        chosen = _distributed_features(points, keys, area)
        return cls(marker, target, points[chosen], desc[chosen], area, _surface_signature(area.crop(gray)),
                   destination_label=observation.destination_label)


def _surface_signature(gray: np.ndarray) -> np.ndarray:
    """Contrast changes at two spatial scales, independent of average brightness."""
    half = cv2.pyrDown(gray.astype(np.float32))
    return cv2.GaussianBlur(half, (0, 0), 1.) - cv2.GaussianBlur(half, (0, 0), 3.)


def _agreement(previous: MapFeatures, current: MapFeatures, matrix: np.ndarray) -> float:
    """Check local normalized correlation across the overlap, independently of ORB keypoints."""
    source, target = previous.signature, current.signature
    transform = matrix.copy()
    origin = np.array([previous.area.x, previous.area.y])
    offset = np.array([current.area.x, current.area.y])
    transform[:, 2] = (matrix[:, :2] @ origin + matrix[:, 2] - offset) / 2
    size = target.shape[1], target.shape[0]
    warped = cv2.warpAffine(source, transform, size)
    overlap = cv2.warpAffine(np.ones_like(source), transform, size)

    def tiles(array):
        return cv2.resize(array, (16, 10), interpolation=cv2.INTER_AREA)

    left, right = tiles(warped**2), tiles(target**2)
    # Ignore missing or featureless cells. Require agreement over a majority
    # of the informative tiles, not simply a high number of point matches.
    valid = (tiles(overlap) > .98) & (left > .2) & (right > .2)
    if valid.sum() < 8:
        return 0.
    correlations = tiles(warped*target)[valid] / np.sqrt(left[valid]*right[valid])
    return float((correlations > .5).mean())


def _align(previous: MapFeatures, current: MapFeatures):
    # A match on a stationary overlay is not sufficient to locate a moving map.
    for layer in alignments(previous, current):
        agreement = _agreement(previous, current, layer.matrix)
        if agreement > .5:
            return layer.matrix, layer.inliers, round(layer.median_error, 2), round(agreement, 3)
    return None


def _pixels(point):
    return np.rint(point).astype(int).tolist()


def _bearing(observation: MapObservation, offset: np.ndarray) -> dict:
    """Angle on this specific map. A character's heading may differ from the camera's."""
    tip = observation.heading_tip
    if tip is None or not any(_pixels(offset)):
        return {}
    dx = tip.x - observation.marker.x
    dy = tip.y - observation.marker.y
    right, down = offset
    angle = degrees(atan2(dx * down - dy * right, dx * right + dy * down))
    return dict(heading_tip=tip.model_dump(), from_heading_clockwise_deg=round(angle, 1))


def _approach(current: MapFeatures) -> dict:
    """Compare positions to one fixed point, even if the previous view selected another target."""
    distances = [float(np.linalg.norm(point-current.destination)) for _, point in current.visits]
    nearest = min(range(len(distances)-1), key=distances.__getitem__)
    label, marker = current.visits[nearest]
    return dict(to=current.destination_label, distance_px=round(distances[-1], 1),
                change_px=round(distances[-1]-distances[-2], 1),
                closest_earlier=dict(visit=nearest+1, label=label, distance_px=round(distances[nearest], 1),
                                     relative_xy=_pixels(marker-current.marker)))


class MapMemory:
    """An independent, bounded set of map observations for exactly one authorized scene."""

    def __init__(self):
        self._surfaces: OrderedDict[str, MapFeatures] = OrderedDict()
        self._lock = Lock()
        self._last = None

    def snapshot(self):
        with self._lock:
            return self._surfaces.copy()

    def restore(self, surfaces):
        with self._lock:
            self._surfaces = surfaces
            self._last = None

    def latest(self):
        with self._lock:
            return deepcopy(self._last)

    def observe(self, observation: MapObservation, image: str) -> dict:
        current = MapFeatures.extract(observation, image)
        name = observation.surface
        with self._lock:
            previous = self._surfaces.get(name)
            event = dict(surface=name, marker=observation.marker.model_dump())
            if current is None:
                event['status'] = 'insufficient_features'
                if observation.clear_destination and previous is not None:
                    self._surfaces[name] = replace(previous, destination=None, destination_label=None)
            elif previous is None:
                event['status'] = 'first_view'
            elif alignment := _align(previous, current):
                matrix, count, error, agreement = alignment

                def project(p):
                    return matrix[:, :2] @ p + matrix[:, 2]

                event.update(status='aligned', inliers=count, median_error_px=error, tile_agreement=agreement,
                             moved_xy=_pixels(current.marker - project(previous.marker)))
                current = replace(current,
                                  landmarks=tuple((key, project(point)) for key, point in previous.landmarks),
                                  visits=tuple((label, project(point)) for label, point in previous.visits))
                if previous.destination is not None and not observation.clear_destination:
                    known = project(previous.destination)
                    if current.destination is None:
                        current = replace(current, destination=known, destination_label=previous.destination_label)
                        event['destination_projected'] = True
                    else:
                        event['previous_destination_xy'] = _pixels(known - current.marker)
                        event['previous_destination_label'] = previous.destination_label
                        event['destination_shift_px'] = round(float(np.linalg.norm(current.destination-known)), 1)
            else:
                event['status'] = 'unmatched'
            if current is not None:
                visits = (*current.visits, (observation.marker_label, current.marker))
                current = replace(current, visits=visits[-10:])
                if len(current.visits) > 1:
                    event['visits'] = current.itinerary()
                landmarks = OrderedDict(current.landmarks)
                for key, point in ((observation.marker_label, current.marker),
                                   (observation.destination_label, current.destination)):
                    if key is not None:
                        landmarks[key] = point
                        landmarks.move_to_end(key)
                if landmarks:
                    current = replace(current, landmarks=tuple(landmarks.items())[-8:])
                    event['landmarks_xy'] = {key: _pixels(point - current.marker)
                                             for key, point in current.landmarks}
                if current.destination is not None:
                    offset = current.destination - current.marker
                    event['to_destination_xy'] = _pixels(offset)
                    event['destination_label'] = current.destination_label
                    event.update(_bearing(observation, offset))
                    if len(current.visits) > 1:
                        event['approach'] = _approach(current)
                self._surfaces[name] = current
                self._surfaces.move_to_end(name)
                if len(self._surfaces) > 6:
                    self._surfaces.popitem(last=False)
            self._last = event
            return deepcopy(event)
