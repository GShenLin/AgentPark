"""Visual recall for previously verified crossings and obstructions. No input replay."""
from __future__ import annotations

from collections import deque
import base64
from dataclasses import dataclass
from threading import Lock
from typing import Literal

import cv2
import numpy as np
from pydantic import Field

from ..realtime.action_space import LIVE_MOVEMENT_KEYS
from ..realtime.policy import Box, Contract
from .visual_alignment import alignments


def _encode_signature(sig: np.ndarray) -> str:
    arr = np.asarray(sig, dtype=np.float32)
    peak = float(np.max(np.abs(arr))) if arr.size else 0.0
    quant = np.clip(np.round((arr / peak) * 127.0), -127, 127).astype(np.int8) if peak > 0 else np.zeros_like(arr, dtype=np.int8)
    return base64.b64encode(quant.tobytes()).decode('ascii')


def _decode_signature(encoded: str) -> np.ndarray:
    raw = np.frombuffer(base64.b64decode(encoded.encode('ascii')), dtype=np.int8).astype(np.float32)
    arr = raw.reshape(8, 12, 20)
    norm = float(np.linalg.norm(arr))
    return arr / norm if norm > 0 else arr


def _summarize_player_actions(player_actions: dict | None) -> dict | None:
    if not isinstance(player_actions, dict):
        return None
    totals: dict[str, int] = {}
    for item in player_actions.get('actions') or ():
        ctrl = item.get('control')
        if not ctrl:
            continue
        totals[ctrl] = totals.get(ctrl, 0) + int(item.get('duration_ms') or 0)
    turned = bool(player_actions.get('pointer_motion_ms'))
    if not totals and not turned:
        return None
    summary: dict = {}
    if totals:
        summary['keys_ms'] = [[k, ms] for k, ms in sorted(totals.items(), key=lambda kv: -kv[1])[:6]]
    if turned:
        summary['pointer_turned'] = True
    return summary


class SavedRoute(Contract):
    """Compact persisted visual landmark transition (no raw images, never executable replay)."""

    signature: str = Field(min_length=64, max_length=4096)
    outcome: Literal['crossed', 'obstructed']
    from_place: str | None = Field(default=None, max_length=120)
    place: str = Field(min_length=1, max_length=120)
    evidence: str = Field(min_length=1, max_length=240)
    movement_ms: list[tuple[str, int, int]] = Field(default_factory=list, max_length=16)
    relative_counts: tuple[int, int] | None = None
    attribution: Literal['agent', 'player', 'mixed'] = 'agent'
    player_observed: dict | None = None


def view_signature(pixels: np.ndarray) -> np.ndarray:
    """Spatial histograms of signed gradients. Preserve neither colors nor source frames."""
    small = cv2.resize(pixels, (320, 180), interpolation=cv2.INTER_AREA)
    gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY) if small.ndim == 3 else small
    dx = cv2.Sobel(gray, cv2.CV_32F, 1, 0)
    dy = cv2.Sobel(gray, cv2.CV_32F, 0, 1)
    magnitude, orientation = cv2.cartToPolar(dx, dy)
    tiles = np.stack([
        cv2.resize(magnitude * np.maximum(np.cos(orientation-angle), 0)**4, (20, 12),
                   interpolation=cv2.INTER_AREA)
        for angle in np.arange(8, dtype=np.float32) * (np.pi/4)
    ])
    # Reduce the contribution of featureless tiles and globally uniform gradients.
    tiles /= np.maximum(np.linalg.norm(tiles, axis=0, keepdims=True), 8)
    tiles -= tiles.mean(axis=0)
    return tiles / max(np.linalg.norm(tiles), 1.)


@dataclass(frozen=True, eq=False)
class ViewGeometry:
    """Sparse landmarks in viewport coordinates. No source image is retained."""
    area: Box
    points: np.ndarray
    descriptors: np.ndarray

    @classmethod
    def extract(cls, pixels: np.ndarray) -> ViewGeometry | None:
        height, width = pixels.shape[:2]
        scale = min(1., 640 / max(width, height))
        if scale < 1:
            pixels = cv2.resize(pixels, (max(1, round(scale*width)), max(1, round(scale*height))),
                                interpolation=cv2.INTER_AREA)
        gray = cv2.cvtColor(pixels, cv2.COLOR_BGR2GRAY) if pixels.ndim == 3 else pixels
        if min(gray.shape) <= 36:
            return None
        orb = cv2.ORB_create(nfeatures=900, nlevels=4, edgeThreshold=18, fastThreshold=7)
        keys, desc = orb.detectAndCompute(gray, None)
        if desc is None or len(keys) < 16:
            return None
        h, w = gray.shape
        return cls(Box(x=0, y=0, width=w, height=h), cv2.KeyPoint_convert(keys), desc)

    def displacement(self, now: ViewGeometry | None) -> dict | None:
        if now is None or now.area != self.area:
            return None
        layer = next(alignments(self, now), None)
        if layer is None or 2*layer.inliers <= layer.candidates:
            return None
        size = np.array([self.area.width, self.area.height])
        matrix = layer.matrix
        center = matrix @ np.append(size / 2, 1.)
        shift = (center/size - .5).round(4)
        return dict(center_shift_xy=shift.tolist(), scale=round(float(np.linalg.norm(matrix[:, 0])), 4),
                    clockwise_deg=round(float(np.degrees(np.arctan2(matrix[1, 0], matrix[0, 0]))), 2),
                    inliers=layer.inliers, pairs=layer.candidates)


@dataclass(frozen=True, eq=False)
class RouteView:
    signature: np.ndarray
    geometry: ViewGeometry | None
    movement_ms: tuple[tuple[str, int, int], ...]
    relative_counts: tuple[int, int]
    counts_per_revolution: int | None = None
    discontinuity: bool = False

    @classmethod
    def capture(cls, pixels: np.ndarray, state: dict):
        return cls(view_signature(pixels), ViewGeometry.extract(pixels),
                   tuple(state.get('movement_ms', ())), tuple(state['relative_counts']),
                   state.get('counts_per_revolution'), bool(state.get('interrupted_policy')))


class TurnHistory:
    """Net mouse commands since earlier views. Never infer a position or grant progress."""

    def __init__(self):
        self._counts = {}
        self._sum = 0
        self._period = None

    def observe(self, index: int, route: RouteView | None) -> None:
        if route is None or route.discontinuity:
            self._counts.clear()
            self._sum = 0
            self._period = None
            if route is None:
                return
        self._period = route.counts_per_revolution
        self._sum += route.relative_counts[0]
        self._counts[index] = self._sum

    def since(self, landmarks) -> dict:
        if len(self._counts) < 2:
            return {}
        origin = next(iter(self._counts))
        current = next(reversed(self._counts))
        deltas = {i: self._sum - self._counts[i] for i in (origin, *landmarks)
                  if i in self._counts and i != current}
        if not any(deltas.values()):
            return {}
        data = dict(mouse_dx_since_view=deltas)
        if self._period:
            data['turn_degrees_since_view'] = {
                i: round((dx * 360 / self._period + 180) % 360 - 180, 1)
                for i, dx in deltas.items()}
        return dict(turn_history=dict(**data, units='positive right, commands only. '
                                     'Camera snaps, collisions or lock-on can change actual heading.'))


@dataclass(frozen=True, eq=False)
class Passage:
    start: np.ndarray
    geometry: ViewGeometry | None
    outcome: Literal['crossed', 'obstructed']
    place: str
    evidence: str
    movement_ms: tuple[tuple[str, int, int], ...]
    relative_counts: tuple[int, int] | None
    attribution: Literal['agent', 'player', 'mixed'] = 'agent'
    player_observed: dict | None = None
    from_place: str | None = None

    def describe(self, score: float, current: RouteView, *, shift_cols: int = 0):
        shift = self.geometry.displacement(current.geometry) if self.geometry else None
        result = dict(similarity=round(score, 3), outcome=self.outcome, place=self.place, evidence=self.evidence,
                      view_alignment=shift, attribution=self.attribution)
        if shift_cols:
            cols = current.signature.shape[2]
            frac = round(shift_cols / cols, 3)
            result['camera_align_x'] = frac
            result['turn_to_align'] = 'right' if shift_cols > 0 else 'left'
        if self.attribution == 'agent':
            result.update(movement_ms=self.movement_ms, relative_counts=self.relative_counts)
        elif self.player_observed:
            result['player_observed'] = self.player_observed
        return result

    def to_saved(self) -> SavedRoute:
        return SavedRoute(
            signature=_encode_signature(self.start),
            outcome=self.outcome,
            from_place=self.from_place[:120] if self.from_place else None,
            place=self.place[:120],
            evidence=self.evidence[:240],
            movement_ms=list(self.movement_ms[:16]) if self.attribution == 'agent' else [],
            relative_counts=self.relative_counts if self.attribution == 'agent' else None,
            attribution=self.attribution,
            player_observed=self.player_observed if self.attribution != 'agent' else None,
        )

    @classmethod
    def from_saved(cls, item: SavedRoute) -> Passage:
        return cls(
            start=_decode_signature(item.signature),
            geometry=None,
            outcome=item.outcome,
            place=item.place,
            evidence=item.evidence,
            movement_ms=tuple(item.movement_ms),
            relative_counts=item.relative_counts,
            attribution=item.attribution,
            player_observed=item.player_observed,
            from_place=item.from_place,
        )


def match_signature(saved: np.ndarray, current: np.ndarray, *, max_shift: int = 5) -> tuple[float, int]:
    """Match with small horizontal yaw tolerance (up to ±max_shift/20 cols) while rejecting static overlays."""
    best_score = 0.0
    best_shift = 0
    for shift in range(-max_shift, max_shift + 1):
        if shift == 0:
            a, b = saved, current
        elif shift > 0:
            a, b = saved[:, :, :-shift], current[:, :, shift:]
        else:
            s = -shift
            a, b = saved[:, :, s:], current[:, :, :-s]
        na = float(np.linalg.norm(a))
        nb = float(np.linalg.norm(b))
        if na <= 1e-6 or nb <= 1e-6:
            continue
        contributions = np.sum((a / na) * (b / nb), axis=0)
        score = float(contributions.sum())
        # Require distributed visual agreement across >=3 spatial quadrants (blocks static HUD/avatar matches).
        mid_r = contributions.shape[0] // 2
        mid_c = contributions.shape[1] // 2
        sectors = (
            float(contributions[:mid_r, :mid_c].sum()),
            float(contributions[:mid_r, mid_c:].sum()),
            float(contributions[mid_r:, :mid_c].sum()),
            float(contributions[mid_r:, mid_c:].sum()),
        )
        if sum(1 for val in sectors if val > 0.05) < 3:
            continue
        min_req = 0.60 if shift == 0 else 0.62 + 0.015 * abs(shift)
        if score >= min_req and (score - 0.01 * abs(shift)) > (best_score - 0.01 * abs(best_shift)):
            best_score = score
            best_shift = shift
    return best_score, best_shift


def _place_bigrams(name: str) -> set[str]:
    clean = ''.join(ch for ch in name.strip().lower() if ch.isalnum())
    if not clean:
        return set()
    if len(clean) < 2:
        return {clean}
    return {clean[i:i + 2] for i in range(len(clean) - 1)}


def _place_similarity(a: str, b: str) -> float:
    if a == b:
        return 1.0
    ba, bb = _place_bigrams(a), _place_bigrams(b)
    if not ba or not bb:
        return 0.0
    return 2.0 * len(ba & bb) / (len(ba) + len(bb))


def _route_identity(item: Passage | SavedRoute) -> tuple[str | None, str, str, str, str]:
    """Directed route dedup identity preserving distinct origins, destinations, outcomes, and attribution."""
    origin = item.from_place[:120] if item.from_place else None
    return (origin, item.place[:120], item.outcome, item.attribution, item.evidence[:80])


class RouteMemory:
    """Scene-local & persistable visual route archive. Describes what followed a similar view, never input replay."""

    def __init__(self):
        self._lock = Lock()
        self._passages: deque[Passage] = deque(maxlen=64)

    def export_records(self, limit: int = 48) -> list[SavedRoute]:
        with self._lock:
            items = tuple(self._passages)
        out: list[SavedRoute] = []
        seen: set[tuple[str | None, str, str, str, str]] = set()
        for item in items:
            key = _route_identity(item)
            if key in seen:
                continue
            seen.add(key)
            out.append(item.to_saved())
            if len(out) >= limit:
                break
        return out

    def import_records(self, records: list[SavedRoute]) -> int:
        if not records:
            return 0
        added = 0
        with self._lock:
            existing = {_route_identity(p) for p in self._passages}
            for item in reversed(records):
                key = _route_identity(item)
                if key in existing:
                    continue
                self._passages.appendleft(Passage.from_saved(item))
                existing.add(key)
                added += 1
        return added

    def record(self, start: RouteView, end: RouteView, event: dict, *, movement=LIVE_MOVEMENT_KEYS) -> bool:
        if event['measuring'] or not event['live'] or event['input_at'] != event['after']:
            return False
        effect = event['effect']
        player_relocated = (
            effect == 'view_only'
            and event.get('player_assisted')
            and event.get('observed_passage')
        )
        crossed = (effect == 'crossed' and (event['credited'] or event.get('observed_passage'))) or player_relocated
        if effect != 'obstructed' and not crossed:
            return False
        if not event['evidence'] or not event['place'] or end.discontinuity:
            return False
        if event.get('player_assisted'):
            # Remember a verified visual passage (including player-demonstrated revisits) with
            # factual observed player motion summary. Never treat as replayable Actor movement_ms.
            if not crossed or event['attribution'] not in ('player', 'mixed'):
                return False
            observed = _summarize_player_actions(event.get('player_actions'))
            passage = Passage(start.signature, start.geometry, 'crossed', event['place'], event['evidence'],
                              (), None, event['attribution'], player_observed=observed,
                              from_place=event.get('from_place'))
            with self._lock:
                self._passages.appendleft(passage)
            return True
        if not end.movement_ms:
            return False
        # Never interpret an interaction, menu action or attack as a reusable movement.
        controls = set(event['controls']) - {'move_relative'}
        if not controls.issubset(movement) or controls != {p[0] for p in end.movement_ms}:
            return False
        if len(end.movement_ms) > 16:
            return False
        passage = Passage(start.signature, start.geometry, effect, event['place'], event['evidence'],
                          end.movement_ms, end.relative_counts, from_place=event.get('from_place'))
        with self._lock:
            self._passages.appendleft(passage)
        return True

    def lookup(self, current: RouteView) -> list[dict]:
        with self._lock:
            passages = tuple(self._passages)
        best = {}
        for item in passages:
            score, shift_cols = match_signature(item.start, current.signature)
            if score <= 0.0:
                continue
            key = item.outcome, item.attribution != 'agent'
            if key not in best or score > best[key][0]:
                best[key] = score, shift_cols, item
        return [
            item.describe(score, current, shift_cols=shift_cols)
            for score, shift_cols, item in sorted(best.values(), key=lambda x: -x[0])
        ]

    def outgoing(self, current_place: str, *, limit: int = 4) -> list[dict]:
        """Return known directed transitions (from_place -> place) independent of 3D camera yaw."""
        if not current_place:
            return []
        with self._lock:
            passages = tuple(self._passages)
        out: list[dict] = []
        seen: set[tuple[str, str, str]] = set()
        for item in passages:
            if item.from_place != current_place or item.place == current_place:
                continue
            key = (item.place, item.outcome, item.attribution)
            if key in seen:
                continue
            seen.add(key)
            row: dict = dict(to_place=item.place, outcome=item.outcome,
                             evidence=item.evidence, attribution=item.attribution)
            if item.attribution == 'agent' and item.movement_ms:
                row['movement_ms'] = item.movement_ms
                row['relative_counts'] = item.relative_counts
            elif item.player_observed:
                row['player_observed'] = item.player_observed
            out.append(row)
            if len(out) >= limit:
                break
        return out

    def known_places(self, *, limit: int = 32) -> list[str]:
        """Return canonical landmark names referenced by stored routes so verifiers reuse exact node names."""
        with self._lock:
            passages = tuple(self._passages)
        names: list[str] = []
        seen: set[str] = set()
        for item in passages:
            for name in (item.from_place, item.place):
                if name and name not in seen:
                    seen.add(name)
                    names.append(name)
                    if len(names) >= limit:
                        return names
        return names

    def path_guidance(self, current_place: str, *, max_depth: int = 8) -> dict | None:
        """Compute shortest directed path to the furthest known traversed destination + dead ends."""
        if not current_place:
            return None
        with self._lock:
            passages = tuple(self._passages)
        adj: dict[str, list[Passage]] = {}
        obstructed_by_node: dict[str, list[str]] = {}
        for item in passages:
            if not item.from_place:
                continue
            if item.outcome == 'obstructed':
                bucket = obstructed_by_node.setdefault(item.from_place, [])
                ev = item.evidence[:80]
                if ev not in bucket:
                    bucket.append(ev)
                continue
            if item.place != item.from_place:
                adj.setdefault(item.from_place, []).append(item)
        candidates = set(adj) | set(obstructed_by_node)
        if not candidates:
            return None
        anchor = current_place
        matched_sim = 1.0
        if anchor not in candidates:
            best_node, best_sim = max(
                ((node, _place_similarity(current_place, node)) for node in candidates),
                key=lambda kv: kv[1],
            )
            if best_sim < 0.45:
                return None
            anchor, matched_sim = best_node, best_sim
        obstructed = list(obstructed_by_node.get(anchor, ()))
        # BFS shortest paths from anchor; prefer the deepest reachable traversed path.
        queue: deque[tuple[str, list[str], Passage | None]] = deque([(anchor, [anchor], None)])
        visited = {anchor}
        best_path: list[str] | None = None
        first_edge: Passage | None = None
        while queue:
            node, path, first = queue.popleft()
            if len(path) > 1 and (best_path is None or len(path) > len(best_path)):
                best_path, first_edge = path, first
            if len(path) >= max_depth:
                continue
            for edge in adj.get(node, ()):
                if edge.place not in visited:
                    visited.add(edge.place)
                    queue.append((edge.place, [*path, edge.place], first or edge))
        result: dict = {}
        if anchor != current_place:
            result['matched_place'] = anchor
            result['place_similarity'] = round(matched_sim, 2)
        if best_path and first_edge:
            result['path'] = best_path
            nxt: dict = dict(to_place=first_edge.place, evidence=first_edge.evidence, attribution=first_edge.attribution)
            if first_edge.attribution == 'agent' and first_edge.movement_ms:
                nxt['movement_ms'] = first_edge.movement_ms
                nxt['relative_counts'] = first_edge.relative_counts
            elif first_edge.player_observed:
                nxt['player_observed'] = first_edge.player_observed
            result['next_hop'] = nxt
        if obstructed:
            result['avoid_obstructed'] = obstructed[:3]
        return result or None
