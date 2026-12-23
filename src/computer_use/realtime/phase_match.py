"""Motion phase proposals from aligned subject tracks, not screen-fixed regions."""
from __future__ import annotations

from collections import deque
from collections.abc import Collection, Iterable
from dataclasses import dataclass
from math import isfinite

import numpy as np
from pydantic import Field
from .policy import Contract
from .impact import MAX_PREDICTION_ERROR_MS, TimingProposal
from .replay_kernel import _DESCRIPTOR_SCALE, _DESCRIPTOR_WEIGHTS, descriptor, triplet, variants
from .subject_tracks import PATCH_SIDES, patch_frame_shape, patch_valid_mask

_SUPERSESSION_FINDINGS = frozenset(('late', 'released_early', 'overlap_with_drop'))
_POSE_WEIGHTS = _DESCRIPTOR_WEIGHTS[:3, 0, 0, 0] / _DESCRIPTOR_SCALE
_POSE_WEIGHT_OUTER = np.outer(_POSE_WEIGHTS, _POSE_WEIGHTS)
_MOTION_WEIGHT_INV = _DESCRIPTOR_SCALE ** 2
_DESCRIPTOR_WEIGHT_SQ = (_DESCRIPTOR_WEIGHTS.reshape(5).astype(np.float64) / _DESCRIPTOR_SCALE) ** 2
_MIN_COMMON_VALID_CELLS = 25


def _phase_progression_ok(pose: np.ndarray, motion: np.ndarray) -> bool:
    if not (np.isfinite(pose).all() and np.isfinite(motion).all()):
        return False
    if float(motion[0]) <= 0. or float(motion[1]) <= 0.:
        return False
    if float(pose[0, 0]) <= 0. or float(pose[1, 1]) <= 0. or float(pose[2, 2]) <= 0.:
        return False
    if not (pose[1, 1] > pose[1, 0] and pose[1, 1] > pose[1, 2]):
        return False
    return bool(max(pose[0, 0], pose[0, 2]) > pose[0, 1] and max(pose[2, 0], pose[2, 2]) > pose[2, 1])


def has_named_phase_progression(live: np.ndarray, ref: np.ndarray) -> bool:
    """Require distinct middle-phase pose alignment and positive sub-movements."""
    lv = live.reshape(5, 100)
    rv = ref.reshape(5, 100)
    pose = (lv[:3] @ rv[:3].T) / _POSE_WEIGHT_OUTER
    motion = (lv[3:] * rv[3:]).sum(axis=1) * _MOTION_WEIGHT_INV
    return _phase_progression_ok(pose, motion)


def _masked_descriptor_parts(arr: np.ndarray, mask: np.ndarray) -> np.ndarray | None:
    p = arr.reshape(3, 100)[:, mask].astype(np.float64)
    p -= p.mean(axis=1, keepdims=True)
    parts = np.vstack((p, p[1] - p[0], p[2] - p[1]))
    parts -= parts.mean(axis=1, keepdims=True)
    norms = np.linalg.norm(parts, axis=1, keepdims=True)
    if not np.isfinite(norms).all():
        return None
    return parts / np.maximum(norms, 1.)


def has_named_valid_fov_support(
    raw_poses: bytes,
    ref_poses_hex: str,
    zoom: int,
    ref_idx: int,
    coords: tuple[tuple[float, float], ...],
    frame_shape: tuple[int, int],
    threshold: float,
) -> bool:
    """Verify edge-touching NamedView matches remain supported on the common in-frame FOV across all 3 phases."""
    side = PATCH_SIDES[zoom]
    common: np.ndarray | None = None
    for x, y in coords:
        mask = patch_valid_mask(x, y, frame_shape, side)
        if mask is not None:
            common = mask if common is None else (common & mask)
    if common is None:
        return True
    flat_mask = common.reshape(100)
    if int(flat_mask.sum()) < _MIN_COMMON_VALID_CELLS:
        return False
    live_u8 = np.frombuffer(raw_poses, np.uint8).reshape(3, 2, 10, 10)[:, zoom]
    ref_u8 = np.frombuffer(bytes.fromhex(ref_poses_hex), np.uint8).reshape(3, 2, 10, 10)[:, ref_idx % 2]
    if ref_idx >= 2:
        ref_u8 = ref_u8[:, :, ::-1]
    lp = _masked_descriptor_parts(live_u8, flat_mask)
    rp = _masked_descriptor_parts(ref_u8, flat_mask)
    if lp is None or rp is None:
        return False
    pose = lp[:3] @ rp[:3].T
    motion = (lp[3:] * rp[3:]).sum(axis=1)
    score = float(((lp * rp).sum(axis=1) * _DESCRIPTOR_WEIGHT_SQ).sum())
    if not isfinite(score) or score < threshold:
        return False
    return _phase_progression_ok(pose, motion)


def _triplet_with_coords(history, coords, span):
    end = history[-1][0]
    a_idx, b_idx = (min(range(len(history)), key=lambda idx: abs(history[idx][0] - t))
                    for t in (end - span, end - span / 2))
    a, b = history[a_idx], history[b_idx]
    if (not a[0] < b[0] < end or abs(end - a[0] - span) > .28 * span
            or abs(end - b[0] - span / 2) > .24 * span):
        return None, None
    raw = a[1] + b[1] + history[-1][1]
    if coords is not None and len(coords) == len(history):
        picked = (coords[a_idx], coords[b_idx], coords[-1])
        if all(c is not None for c in picked):
            return raw, picked
    return raw, None


class View(Contract):
    subject: int = Field(gt=0)
    anchor: int
    lead_ms: int = Field(ge=80, le=2000)
    span_ms: int = Field(ge=100, le=400)
    poses: str = Field(pattern='^[0-9a-f]{1200}$')
    threshold: float = Field(gt=0, le=1)
    margin: float = Field(ge=0)


class NamedView(View):
    source: str
    verified: bool = False


class Study(Contract):
    frame: int
    at_ms: int
    tested: int = Field(ge=0)
    passes: int = Field(ge=0)
    candidates: list[View]
    timing: TimingProposal | None = None

    def superseded_parent(self, *, refuted: Collection[str] = ()) -> str | None:
        """Return parent_key only when this study carries valid, unrefuted replacement evidence."""
        timing = self.timing
        if timing is None or timing.anchor_frame is None:
            return None
        evidence = timing.evidence
        parent = evidence.parent_key
        if not parent or parent == evidence.key or evidence.key in refuted:
            return None
        if evidence.response is None or evidence.press_lead_ms is None:
            return None
        if evidence.overlap or evidence.missing_companion:
            return None
        if timing.finding not in _SUPERSESSION_FINDINGS:
            return None
        if evidence.predicted_frame is None or evidence.predicted_frame >= self.frame:
            return None
        if evidence.predicted_error_ms is None or abs(evidence.predicted_error_ms) > MAX_PREDICTION_ERROR_MS:
            return None
        return parent

    def summary(self):
        return dict(frame=self.frame, at_ms=self.at_ms, tested=self.tested, passes=self.passes,
                    timing=self.timing.describe() if self.timing else None,
                    candidates=[v.model_dump(exclude={'poses'}) for v in self.candidates])


def superseded_parent_keys(studies: Iterable[Study], *, refuted: Collection[str] = ()) -> frozenset[str]:
    """Collect parent keys validly superseded by unrefuted replacement trials."""
    refuted_keys = refuted if isinstance(refuted, (set, frozenset)) else frozenset(refuted)
    return frozenset(
        parent
        for study in studies
        if (parent := study.superseded_parent(refuted=refuted_keys)) is not None
    )


@dataclass(frozen=True)
class Match:
    item: int
    subject: int
    contact: int
    score: float
    mirror: bool
    tempo: float
    scale_pair: tuple[int, int]


class Phases:
    def __init__(self):
        self.history = {}
        self._coords = {}
        self.stage = {}
        self.proposals = {}
        self.seen = deque(maxlen=100)
        self.segment = None
        self.templates = []
        self.matrix = None
        self.frames = 0

    def install(self, templates):
        self.templates = list(templates)
        self.spans = sorted({120, 200, 280, *(v.span_ms for v in self.templates)})
        self.matrix = (np.vstack([variants(bytes.fromhex(t.poses)) for t in self.templates])
                       if self.templates else None)

    def _named_candidate_valid(
        self, view: NamedView, ref_offset: int, q: int, zoom: int, ref: int, queries, raw_queries, frame_shape,
    ) -> tuple[int, float] | None:
        subject, span, live = queries[q]
        tempo = span / view.span_ms
        if not (.65 <= tempo <= 1.55 and has_named_phase_progression(live[zoom], self.matrix[ref_offset + ref])):
            return None
        if raw_queries is not None and frame_shape is not None:
            raw, coords = raw_queries[q]
            if coords is not None and not has_named_valid_fov_support(
                raw, view.poses, zoom, ref, coords, frame_shape, view.threshold,
            ):
                return None
        return subject, tempo

    def _best_named_match(
        self, i: int, view: NamedView, slab: np.ndarray, queries, ms: int, *, raw_queries=None, frame_shape=None,
    ) -> Match | None:
        peak = int(slab.argmax())
        q, rest = divmod(peak, 8)
        zoom, ref = divmod(rest, 4)
        score = float(slab[q, zoom, ref])
        ref_offset = i * 4
        if np.isfinite(score):
            if score < view.threshold:
                return None
            checked = self._named_candidate_valid(view, ref_offset, q, zoom, ref, queries, raw_queries, frame_shape)
            if checked is not None:
                subject, tempo = checked
                return Match(i, subject, ms + round(view.lead_ms * tempo), round(score, 5),
                             ref >= 2, tempo, (zoom, ref % 2))
        flat = np.asarray(slab, dtype=np.float64).ravel(order='C')
        above = np.flatnonzero(np.isfinite(flat) & (flat >= view.threshold))
        if above.size == 0:
            return None
        for idx in above[np.argsort(-flat[above], kind='stable')]:
            pos = int(idx)
            if pos == peak and np.isfinite(score):
                continue
            q, rest = divmod(pos, 8)
            zoom, ref = divmod(rest, 4)
            checked = self._named_candidate_valid(view, ref_offset, q, zoom, ref, queries, raw_queries, frame_shape)
            if checked is not None:
                subject, tempo = checked
                return Match(i, subject, ms + round(view.lead_ms * tempo), round(float(flat[pos]), 5),
                             ref >= 2, tempo, (zoom, ref % 2))
        return None

    def observe(self, ms, segment, subjects, *, frame_shape=None):
        if segment != self.segment:
            self.history.clear()
            self._coords.clear()
            self.stage.clear()
            self.proposals.clear()
            self.segment = segment
        self.history = {k: v for k, v in self.history.items() if ms-v[-1][0] <= 130}
        self._coords = {k: v for k, v in self._coords.items() if k in self.history}
        self.stage = {k:v for k,v in self.stage.items() if k in self.history and ms <= v[1]+250}
        self.proposals = {k:v for k,v in self.proposals.items() if k in self.stage}
        work_shape = patch_frame_shape(frame_shape) if frame_shape is not None else None
        queries = []
        raw_queries = []
        for s in subjects:
            history = self.history.setdefault(s.number, deque(maxlen=24))
            coords = self._coords.setdefault(s.number, deque(maxlen=24))
            history.append((ms, s.views))
            sx, sy = getattr(s, 'x', None), getattr(s, 'y', None)
            coords.append((sx, sy) if sx is not None and sy is not None else None)
            if self.matrix is None:
                continue
            for span in self.spans:
                raw, sample_coords = _triplet_with_coords(history, coords, span)
                if raw is not None:
                    queries.append((s.number, span, descriptor(raw)))
                    raw_queries.append((raw, sample_coords))
        if not queries:
            return []
        self.frames += 1
        scores = (np.stack([q[-1] for q in queries]) @ self.matrix.T).reshape(len(queries), 2, -1, 4)
        best = {}
        for i, view in enumerate(self.templates):
            slab = scores[:, :, i, :]
            for index, (_, duration, _) in enumerate(queries):
                if not .65 <= duration/view.span_ms <= 1.55:
                    slab[index] = -1
            if isinstance(view, NamedView):
                hit = self._best_named_match(
                    i, view, slab, queries, ms, raw_queries=raw_queries, frame_shape=work_shape,
                )
                if hit is not None:
                    best[i] = hit
                continue
            peak = int(slab.argmax())
            q, rest = divmod(peak, 8)
            zoom, ref = divmod(rest, 4)
            subject, span, _ = queries[q]
            tempo = span/view.span_ms
            score = float(slab[q, zoom, ref])
            if .65 <= tempo <= 1.55 and score >= view.threshold:
                best[i] = Match(i, subject, ms+round(view.lead_ms*tempo), round(score, 5),
                                ref >= 2, tempo, (zoom, ref % 2))
        return sorted(best.values(), key=lambda p: -p.score)

    def mark(self, subject, ms, contact, move, *, proposal=None):
        self.proposals.pop(subject, None)
        if proposal:
            self.proposals[subject] = proposal
        self.stage[subject] = (ms, contact, move)
        self.seen.append(dict(subject=subject, move=move, observed_ms=ms, contact_ms=contact))

    def prune_proposals(self, active: Collection[str]) -> None:
        """Drop invalidated provisional impact stages and proposals while keeping all other stages."""
        stale = {
            subject
            for subject, proposal in self.proposals.items()
            if proposal.evidence.key not in active
        }
        if not stale:
            return
        self.proposals = {k: v for k, v in self.proposals.items() if k not in stale}
        self.stage = {
            k: v for k, v in self.stage.items()
            if k not in stale or v[2] is not None
        }

    def describe(self, ms, subjects):
        rows = []
        for s in subjects:
            if s.number not in self.stage:
                continue
            start, contact, move = self.stage[s.number]
            fraction = (ms-start)/max(1, contact-start)
            phase = ('recovery' if ms > contact+65 else 'contact_window' if ms >= contact-65
                     else 'approach' if fraction >= .5 else 'windup')
            rows.append(dict(subject=s.number, move=move, hypothesis=phase,
                             remaining_ms=contact-ms, observed_motion=s.phase))
            if s.number in self.proposals:
                rows[-1]['prior_drop_experiment'] = self.proposals[s.number].describe()
        return rows
