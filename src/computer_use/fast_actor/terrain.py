"""Local, image-space evidence for walking. Never dispatch or infer a world-space route."""
from __future__ import annotations

import base64
from dataclasses import dataclass
from functools import lru_cache
from threading import Lock
from time import perf_counter

import cv2
import numpy as np

from ..contracts import ComputerUseError
from ..realtime.model_assets import (
    TERRAIN_DEPTH, TERRAIN_SEGMENTATION, cached_model_path, ensure_model_asset,
)

# ADE20K zero-based ids. Persons and unclassified pixels are occlusions, not barriers.
_SURFACES = (3, 6, 9, 11, 13, 28, 29, 46, 52, 53, 54, 59, 61, 91, 94, 96, 101, 121, 140)
_STEPS = (53, 59, 96, 121)
_SOLIDS = (0, 1, 4, 10, 15, 19, 20, 24, 25, 32, 34, 38, 41, 42, 79, 83, 93, 95, 111, 115)
_MEAN = np.float32([.485, .456, .406])
_STD = np.float32([.229, .224, .225])


@dataclass(frozen=True)
class Corridor:
    left: int
    right: int
    y: int
    stairs: bool


@dataclass(frozen=True)
class Terrain:
    corridors: tuple[Corridor, ...]
    near_solids: tuple[str, ...]
    transitions: tuple[tuple[int, int, int, int], ...] = ()
    width: int = 0
    side_ground: tuple[str, ...] = ()
    divider: bool = False

    def guidance(self, stopped: bool, *, lateral=()) -> str:
        if not (self.corridors or self.near_solids or self.transitions):
            return ''
        lanes = [(c.left, c.right, c.y, 'steps' if c.stairs else 'ground') for c in self.corridors]
        prompt = (f'\nLocal vision on current frame only. Nearby solid sectors {list(self.near_solids)}. '
                  f'Ground connected to the foreground [x_start,x_end,y,type] {lanes}. '
                  'Verify continuity from the feet and check the destination. These are cross sections, '
                  'not steering targets. The avatar may split one path. Ignore these estimates on UI.')
        if self.transitions:
            prompt += (f' Possible elevation changes (stairs, xywh): {list(self.transitions)}. '
                       'These can be separate from nearby ground. Verify the access edge visually.')
            centers = [x + w//2 for x, _, w, _ in self.transitions]
            prompt += (f' Candidate center columns {centers} of {self.width}. For a visible ascent '
                       'or descent choose the correct entrance visually. If you need to turn toward '
                       'it use drive.aim_x in pixels in pan view. Use turn_deg for off-screen scans. '
                       'Look along the centerline through the far end, away from both side walls.')
            if all(x > self.width/2 or x+w < self.width/2 for x, _, w, _ in self.transitions):
                prompt += (' These openings are OFF CENTER. If heading up or down, first face '
                           'the entrance or move laterally into its width. Straight travel now '
                           'could pass alongside it. Verify the new bearing.')
        if self.side_ground:
            prompt += (f' Visible lower ground at the {self.side_ground[0]} edge beyond a near face. '
                       'Side view of steps or a raised platform? The vertical side is a barrier. '
                       'Find the low end where ground meets the first tread. If blocked, create space '
                       'with a short lateral move toward verified ground or a short retreat, then face the '
                       'entrance from below. Check ground continuity before advancing. Do not track '
                       'the top rim as an entrance.')
        elif self.near_solids and (stopped or (not self.corridors and not self.transitions)):
            prompt += (' If touching a barrier in the world, regain space first with a short retreat '
                       'on known ground. Avoid pushing toward distant objects behind it.')
        elif self.corridors and not self.near_solids:
            prompt += (' Prefer the continuous interior of the path, looking beyond the next bend. '
                       'On an aligned open path use view=pan with forward travel, no camera motion '
                       'or keys_ms. Reserve track for distinctive landmarks that require steering. '
                       'Repeated steps and floor texture make unstable targets.')
        if lateral and (stopped or self.side_ground or (self.near_solids and not self.corridors)):
            prompt += (f' Lateral bindings for this view: {dict(lateral)}. Compare the character’s '
                       'feet (possibly off-center) with the low opening. If offset and the intervening '
                       'floor is safe, use a short strafe alone toward the entrance with a steady camera '
                       '(pan view, lateral key only, bounded keys_ms). Check displacement before going '
                       'forward. Camera alignment or tracking alone cannot clear a wall beside the feet.')
        return prompt


def terrain_evidence(labels: np.ndarray, inverse: np.ndarray, size: tuple[int, int]) -> Terrain:
    """Intersect foreground-connected surface components with receding depth profiles."""
    if (labels.ndim != 2 or min(labels.shape) < 32 or inverse.ndim != 2
            or not np.isfinite(inverse).all() or not inverse.size):
        raise ComputerUseError('Invalid local terrain prediction.')
    h, w = labels.shape
    lo, hi = np.percentile(inverse, [5, 95])
    if hi <= lo:
        return Terrain((), ())
    depth = (cv2.resize(inverse, (w, h), interpolation=cv2.INTER_AREA) - lo) / (hi-lo)
    # Test broad solid coverage in the lower view. Never infer a clear sector by negation.
    solid = np.isin(labels, _SOLIDS) & (depth >= .45)
    # Receding steps and sloped ground sometimes share a masonry class with
    # the wall. Require a near face without a strong receding depth gradient.
    top, bottom, delta = h//2, 7*h//8, h//16
    recession = depth[top+delta:bottom+delta] - depth[top-delta:bottom-delta]
    band = solid[top:bottom] & (recession < 2*delta/h)
    near = tuple(name for name, region in zip(('left', 'center', 'right'), np.array_split(band, 3, axis=1))
                 if region.mean() >= .35)

    floor = np.isin(labels, _SURFACES).astype(np.uint8)
    # Separate surfaces across depth jumps even when both banks share the same label.
    jumps = np.abs(np.diff(depth, axis=0)) > .20
    floor[:-1][jumps] = 0
    floor[:, :-1][np.abs(np.diff(depth, axis=1)) > .20] = 0
    radius = max(1, min(h, w)//48)
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2*radius+1,)*2)
    # Sweep up from the foreground. An unconstrained flood fill could walk around
    # a fence and label the entire surface behind it as an immediate opening.
    clearance = cv2.erode(floor, kernel)
    feet = slice(13*h//16, 15*h//16)
    reachable = np.zeros_like(clearance)
    for y in range(feet.stop-1, 3*h//8-1, -1):
        prev = reachable[y+1]
        current = reachable[y]
        current[:] = prev
        if y % 2 == 0:
            current[1:] |= prev[:-1]
            current[:-1] |= prev[1:]
        if y >= feet.start:
            current[w//6:5*w//6] = 1
        current &= clearance[y]
    count, parts = cv2.connectedComponents(reachable, connectivity=4)
    lanes = []
    for seed in range(1, count):
        component = parts == seed
        if not component[feet].any():
            continue
        base = np.median(depth[feet][component[feet]])
        # Use the furthest supported cross section. Keep separate openings at that row.
        for y in range(3*h//8, 11*h//16, radius):
            row = component[y] & (depth[y] < base - .10)
            edges = np.flatnonzero(np.diff(np.r_[False, row, False]))
            runs = [(a, b) for a, b in edges.reshape(-1, 2) if b-a >= w//12]
            if not runs:
                continue
            for a, b in runs:
                steps = np.isin(labels[y:y+radius, a:b], _STEPS).mean() > .5
                lanes.append(Corridor(round(a*size[0]/w), round(b*size[0]/w), round(y*size[1]/h), bool(steps)))
            break
    # A transition may be across a landing or temporarily separated by the
    # avatar. Keep it distinct from evidence of a connected foreground path.
    stairs = np.isin(labels, _STEPS).astype(np.uint8)
    boxes = cv2.connectedComponentsWithStats(stairs, connectivity=4)[2][1:]
    transitions = []
    for x, y, bw, bh, pixels in sorted(boxes, key=lambda item: -item[4]):
        if bw < w/8 or bh < h/12 or pixels < w*h/100 or y >= feet.start:
            continue
        transitions.append((round(x*size[0]/w), round(y*size[1]/h),
                            round(bw*size[0]/w), round(bh*size[1]/h)))
    # A path outside the foreground sweep may be visible beside a ledge.
    # Keep it separate: a drop or an occluded gap could prevent crossing.
    sides = []
    for name, opposite, xs in (('left', 'right', slice(0, w//5)),
                               ('right', 'left', slice(4*w//5, w))):
        if name in near or not ('center' in near or opposite in near):
            continue
        # On a receding plane the gradient can be very small at the far end.
        # Compare column medians over two strips instead of testing each pixel.
        upper = depth[5*h//8:3*h//4, xs]
        lower = depth[13*h//16:15*h//16, xs]
        receding = np.median(lower, axis=0) - np.median(upper, axis=0) > .10
        supported = clearance[5*h//8:15*h//16, xs].sum(axis=0) >= h//16
        if (supported & receding).mean() >= .5:
            sides.append(name)
    side_ground = tuple(sides) if len(sides) == 1 else ()
    lanes.sort(key=lambda c: c.left)
    # A split silhouette alone is not a decision point. Require an obstacle
    # between two supported ground runs, excluding the avatar and the HUD.
    divider = False
    for left, right in zip(lanes, lanes[1:]):
        a, b = round(left.right*w/size[0]), round(right.left*w/size[0])
        row = round(max(left.y, right.y)*h/size[1])
        if b-a >= w//12 and solid[row-h//12:row+h//12, a:b].mean() >= .5:
            divider = True
    return Terrain(tuple(lanes), near, tuple(transitions), size[0], side_ground, divider)


def _run(session, bgr, size):
    rgb = cv2.resize(bgr, size, interpolation=cv2.INTER_LINEAR)[:, :, ::-1]
    x = (rgb.astype(np.float32)/255 - _MEAN) / _STD
    feed = np.ascontiguousarray(x.transpose(2, 0, 1)[None])
    return session.run(None, {'pixel_values': feed})[0][0]


class TerrainModels:
    def __init__(self, paths):
        import onnxruntime as ort
        opts = ort.SessionOptions()
        opts.intra_op_num_threads = 2
        opts.enable_mem_pattern = False
        opts.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
        # Navigation inference runs once per visual decision, concurrently with
        # DirectML tracking and capture. Keep that device isolated from these sessions.
        providers = ['CPUExecutionProvider']
        self.segment, self.depth = [ort.InferenceSession(str(p), sess_options=opts, providers=providers)
                                    for p in paths]
        self.lock = Lock()

    def predict(self, bgr, *, wait=True):
        h, w = bgr.shape[:2]
        # Dynamic ViT input must be a multiple of the patch size.
        scale = 28 / max(h, w)
        size = tuple(14 * max(1, round(axis*scale)) for axis in (w, h))
        if not self.lock.acquire(blocking=wait):
            return None
        try:
            logits = _run(self.segment, bgr, (512, 512))
            depth = _run(self.depth, bgr, size)
        finally:
            self.lock.release()
        if logits.shape != (150, 128, 128) or depth.shape != size[::-1] or not np.isfinite(logits).all():
            raise ComputerUseError('Unexpected terrain model output.')
        return terrain_evidence(logits.argmax(0), depth, (w, h))


@lru_cache(maxsize=1)
def _load(paths):
    return TerrainModels(paths)


class TerrainGuide:
    """Installed as a pair. Missing or corrupt files in a partial installation are errors."""
    def __init__(self, models):
        self.models = models
        self.reviews = []
        self._last = None

    @classmethod
    def installed(cls):
        specs = (TERRAIN_SEGMENTATION, TERRAIN_DEPTH)
        if not any(cached_model_path(s).exists() for s in specs):
            return None
        return cls(_load(tuple(ensure_model_asset(s, download=False) for s in specs)))

    def review(self, seq, image, state, *, directions, controls):
        start = perf_counter()
        # Identical viewports recur during a schema retry or a real stop.
        # Reuse only the image inference, never the action or travel state.
        cached = self._last is not None and self._last[0] == image[2]
        if cached:
            prediction = self._last[1]
        else:
            raw = np.frombuffer(base64.b64decode(image[2], validate=True), np.uint8)
            bgr = cv2.imdecode(raw, cv2.IMREAD_COLOR) if raw.size else None
            if bgr is None:
                raise ComputerUseError('Unreadable terrain viewport.')
            prediction = self.models.predict(bgr)
            self._last = image[2], prediction
        stopped = state.get('travel') == 'stopped_on_stillness'
        self.reviews.append(dict(frame=seq, ms=round((perf_counter()-start)*1000, 1),
                                 passages=[[c.left, c.right, c.y, c.stairs] for c in prediction.corridors],
                                 near=list(prediction.near_solids), transitions=list(prediction.transitions),
                                 side_ground=list(prediction.side_ground), stopped=stopped, cached=cached))
        lateral = [(side, key) for side, key in (('left', directions.left), ('right', directions.right))
                   if key and key in controls]
        return prediction.guidance(stopped, lateral=lateral)

    def stats(self):
        return dict(providers=[s.get_providers()[0] for s in (self.models.segment, self.models.depth)],
                    samples=len(self.reviews), recent=self.reviews[-12:])
