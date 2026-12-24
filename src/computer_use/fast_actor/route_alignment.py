"""Bind a route chosen on the review image to the scene at dispatch time."""
from __future__ import annotations

from dataclasses import dataclass, replace
from math import sqrt
from time import perf_counter

import cv2
import numpy as np

from ..realtime.capture import Frame
from ..realtime.combat_observation import explicit_combat_intent
from ..realtime.drive_contracts import Drive, LIVE_EDGE_MAX_AGE
from ..realtime.policy import Box
from ..realtime.scene_expansion import matches_view


@dataclass(frozen=True)
class RouteAlignment:
    frame: Frame
    drive: Drive
    rejection: str | None = None
    approach_scale: float = 1.0

    def preserve_approach_scale(self, patch):
        # Arrival is relative to the review box, not the later tracker seed.
        return replace(patch, approach_scale=self.approach_scale)

    def expired(self, now: float) -> str | None:
        if self.rejection:
            return self.rejection
        if not 0 <= now - self.frame.captured <= LIVE_EDGE_MAX_AGE:
            return 'route_sample_expired'
        return None


_LK = dict(winSize=(17, 17), maxLevel=2, criteria=(
    cv2.TERM_CRITERIA_COUNT | cv2.TERM_CRITERIA_EPS, 15, .03))


def _locate(before, at, samples, target: Box, scale: float) -> Box | None:
    """Follow the actor's original corners, never re-seed from nearby scenery."""
    x, y, w, h = (round(v * scale) for v in (target.x, target.y, target.width, target.height))
    patch = before[y:y+h, x:x+w]
    if min(patch.shape) < 5 or patch.std() < 8:
        return None
    points = cv2.goodFeaturesToTrack(patch, maxCorners=48, qualityLevel=.015, minDistance=3)
    if points is None or len(points) < 4:
        return None
    points = points.reshape(-1, 2) + np.float32([x, y])
    original = points.copy()
    required = max(4, (len(points)+2)//3)
    center = np.float32([x+w/2, y+h/2])
    growth = 1.
    for captured, after in samples:
        if not 0 < captured - at <= LIVE_EDGE_MAX_AGE or before.shape != after.shape:
            return None
        nxt, found, _ = cv2.calcOpticalFlowPyrLK(before, after, points, None, **_LK)
        rev, back, _ = cv2.calcOpticalFlowPyrLK(after, before, nxt, None, **_LK)
        valid = ((found.ravel() == 1) & (back.ravel() == 1)
                 & (np.linalg.norm(rev - points, axis=1) <= 1.5))
        points, original = nxt[valid], original[valid]
        if len(points) < required:
            return None
        # Fit relative to the source at each step to avoid compounding scale error.
        # Express the tolerance in source pixels as the passage expands.
        model, keep = cv2.estimateAffinePartial2D(
            original, points, ransacReprojThreshold=2. * max(1., growth))
        if model is None or keep.sum() < required:
            return None
        # A temporary outlier in one fit need not disappear from the next
        # if its forward/backward correspondence is still intact.
        support = original[keep.ravel() == 1]
        if np.any(np.ptp(support, axis=0) < np.array([w, h]) * .25):
            return None
        growth = float(np.linalg.norm(model[:, 0]))
        if model[0, 0] < .9 * growth:
            return None
        center = model @ (x+w/2, y+h/2, 1.)
        if np.any(center < 0) or np.any(center >= after.shape[::-1]):
            return None
        before, at = after, captured
    left, top = np.rint((center - np.array([w, h]) * growth / 2) / scale).astype(int)
    width, height = round(target.width*growth), round(target.height*growth)
    if min(left, top) < 0 or min(width, height) < 12 or max(width, height) > 2048:
        return None
    return Box(x=int(left), y=int(top), width=width, height=height)


def align_route(source, latest, detector, drive: Drive, decision, *, in_combat: bool) -> RouteAlignment | None:
    """Only plain traversal has a route target. Leave other policy types intact."""
    if (in_combat or decision.kind != 'drive' or not drive.travel
            or drive.chunk or drive.watch or drive.icon_watch
            or decision.menu_control or decision.map_view or explicit_combat_intent(drive, decision=decision)):
        return None
    if drive.view != 'track' and (drive.aim_x is None or drive.aim_x * 2 == detector.area.width):
        return None
    if (latest is None or latest.seq < source.seq or latest.captured < source.captured
            or not isinstance(latest.pixels, np.ndarray) or not isinstance(source.pixels, np.ndarray)):
        return RouteAlignment(source, drive, 'route_sample_missing')
    checked = RouteAlignment(latest, drive)
    if reason := checked.expired(perf_counter()):
        return RouteAlignment(latest, drive, reason)
    before, after = (cv2.cvtColor(detector.viewport(f.pixels), cv2.COLOR_BGR2GRAY)
                     for f in (source, latest))
    if drive.view == 'pan':
        # A pixel column has no depth or height. Never invent a landmark for it.
        if not matches_view(*(cv2.resize(im, (96, 54), interpolation=cv2.INTER_AREA)
                              for im in (before, after))):
            return RouteAlignment(latest, drive, 'route_view_changed')
        return checked
    samples = detector.route_samples.between(source.seq, latest.seq)
    if source.seq != latest.seq:
        samples.append((latest.captured, after))
    box = _locate(before, source.captured, samples, drive.target, detector.scale)
    if (box is None or box.x + box.width > detector.area.width
            or box.y + box.height > detector.area.height):
        return RouteAlignment(latest, drive, 'route_landmark_unconfirmed')
    x, y, w, h = (round(v * detector.scale) for v in (box.x, box.y, box.width, box.height))
    if after[y:y+h, x:x+w].std() < 8:
        return RouteAlignment(latest, drive, 'route_landmark_unconfirmed')
    growth = sqrt((box.width * box.height) / (drive.target.width * drive.target.height))
    return RouteAlignment(latest, drive.model_copy(update={'target': box}), approach_scale=growth)


def suspend_open_loop_travel(writer) -> bool:
    """Under the scheduler lock, let the writer release an untracked hold next tick."""
    prior = writer.drive
    if (not prior or not prior.travel or prior.view != 'pan' or prior.keys_ms is not None
            or prior.chunk or prior.watch or prior.icon_watch or prior.observe_motion
            or writer.travel.stopped or writer.pending or writer.chunks.reflex
            or writer.policy_combat or writer.reactions.gauge_fired or explicit_combat_intent(prior)
            or (writer.short and (writer.short.combat_active or writer.short.guard is not None))):
        return False
    writer.travel.stopped = True
    return True
