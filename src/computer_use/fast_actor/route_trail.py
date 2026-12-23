"""Continuous game-agnostic visual breadcrumb trails for multi-turn 3D/2D wayfinding.

Samples compact, pixel-free gradient signatures every ~1.8s during active travel
(agent or player-assisted) so fast sprints through multiple corners are captured
without waiting for 10-second Actor decision boundaries. Committed trails provide
read-only visual hop guidance (never executable input replay).
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field, replace
from typing import Literal

import numpy as np
from pydantic import Field

from ..realtime.combat_observation import (
    CONTINUOUS_GAP_MS, LOSS_CONFIRM_FRAMES, LOSS_CONFIRM_MS, VISIBLE_CONFIRM_FRAMES, VISIBLE_CONFIRM_MS,
)
from ..realtime.policy import Contract
from .route_memory import _decode_signature, _encode_signature, match_signature, view_signature
from .route_trail_intervals import summarize_interval as _summarize_interval


class Breadcrumb(Contract):
    """One compact visual waypoint along a multi-step traversal (no raw pixels)."""

    signature: str = Field(min_length=64, max_length=4096)
    offset_ms: int = Field(ge=0)
    next_keys_ms: list[tuple[str, int]] = Field(default_factory=list, max_length=6)
    next_yaw_dx: int = 0
    camera_turn_vp: float = 0.0
    turn_dir: Literal['left', 'right', 'straight'] = 'straight'
    pointer_turned: bool = False
    source: Literal['agent', 'player', 'mixed'] = 'agent'


class SavedTrail(Contract):
    """Directed chain of visual breadcrumbs leading into a verified encounter or landmark."""

    destination: str = Field(min_length=1, max_length=120)
    source: Literal['agent', 'player', 'mixed'] = 'agent'
    steps: list[Breadcrumb] = Field(min_length=2, max_length=36)


@dataclass
class _DraftCrumb:
    ms: int
    signature: np.ndarray
    next_keys_ms: list[tuple[str, int]]
    next_yaw_dx: int = 0
    camera_turn_vp: float = 0.0
    turn_dir: Literal['left', 'right', 'straight'] = 'straight'
    pointer_turned: bool = False
    source: Literal['agent', 'player', 'mixed'] = 'agent'


@dataclass
class _AbsenceCounter:
    """Continuous un-obscured absence accumulator reusing CombatObservationTracker thresholds."""

    since_ms: int | None = None
    frames: int = 0

    def clear(self) -> None:
        self.since_ms, self.frames = None, 0

    def observe(self, ms: int, *, continuous: bool, observation_lost: bool) -> bool:
        self.since_ms, self.frames = (ms, 1) if (not continuous or self.since_ms is None) else (self.since_ms, self.frames + 1)
        return bool(observation_lost or (self.frames >= LOSS_CONFIRM_FRAMES and ms - self.since_ms >= LOSS_CONFIRM_MS))


@dataclass
class _CandidateEntry:
    """Immutable pre-entry breadcrumb snapshot held until independent combat confirmation."""

    boundary_ms: int
    steps: tuple[tuple[int, Breadcrumb], ...]
    visible_since_ms: int
    visible_frames: int = 1
    confirmed_visible: bool = False
    absence: _AbsenceCounter = field(default_factory=_AbsenceCounter)

    def note_present(self, ms: int, *, continuous: bool) -> None:
        self.absence.clear()
        if self.confirmed_visible:
            return
        if continuous:
            self.visible_frames += 1
            if self.visible_frames >= VISIBLE_CONFIRM_FRAMES and ms - self.visible_since_ms >= VISIBLE_CONFIRM_MS:
                self.confirmed_visible = True
        else:
            self.visible_since_ms, self.visible_frames = ms, 1

    def expired_on_absence(self, ms: int, *, continuous: bool, observation_lost: bool) -> bool:
        return not self.confirmed_visible or self.absence.observe(
            ms, continuous=continuous, observation_lost=observation_lost,
        )

    def to_trail(self, ms: int, max_span_ms: int) -> SavedTrail | None:
        if ms < self.boundary_ms:
            return None
        kept = [(at_ms, step) for at_ms, step in self.steps if 0 <= ms - at_ms <= max_span_ms]
        if len(kept) < 2:
            return None
        t0 = kept[0][0]
        aligned = [step.model_copy(update={'offset_ms': max(0, at_ms - t0)}) for at_ms, step in kept]
        sources = {step.source for step in aligned}
        trail_src: Literal['agent', 'player', 'mixed'] = (
            'player' if sources == {'player'} else 'agent' if sources == {'agent'} else 'mixed'
        )
        return SavedTrail(destination='combat_encounter', source=trail_src, steps=aligned)


class TrailRecorder:
    """Lightweight capture-thread breadcrumb recorder. Commits trails on verified combat entry or arrival."""

    INTERVAL_MS = 1800
    MAX_TRAIL_SPAN_MS = 180_000
    MAX_STEPS = 36

    def __init__(self) -> None:
        self._draft: deque[_DraftCrumb] = deque(maxlen=self.MAX_STEPS)
        self._last_sample_ms, self._accum_turn_right_vp = -10_000, 0.0
        self._in_combat = self._saw_resource_absent = self._saw_resource_present = False
        self._last_observe_ms: int | None = None
        self._last_segment: int | None = None
        self._absence = _AbsenceCounter()
        self._candidate_entry: _CandidateEntry | None = None
        self.completed: list[SavedTrail] = []

    def _clear_draft_buffer(self) -> None:
        self._draft.clear()
        self._last_sample_ms, self._accum_turn_right_vp = -10_000, 0.0

    def reset_draft(self) -> None:
        self._clear_draft_buffer()
        self._candidate_entry = None

    def on_discontinuity(self) -> None:
        """Break absence continuity across capture gaps, focus pauses, or segment boundaries."""
        self._last_observe_ms = None
        self._absence.clear()
        self._accum_turn_right_vp = 0.0
        if self._candidate_entry is not None:
            self._candidate_entry.absence.clear()

    def observe_camera(self, camera_dx_frac: float | None) -> None:
        """Integrate RANSAC background horizontal shift (-dx = camera turned right in viewport widths)."""
        if self._in_combat:
            return
        if camera_dx_frac is not None and abs(camera_dx_frac) >= 0.002:
            self._accum_turn_right_vp += -float(camera_dx_frac)

    @staticmethod
    def _turn_dir(turn_right_vp: float) -> Literal['left', 'right', 'straight']:
        return 'right' if turn_right_vp >= 0.12 else 'left' if turn_right_vp <= -0.12 else 'straight'

    def _build_trail_steps(
        self, ms: int, edges, player_trace,
    ) -> tuple[tuple[tuple[int, Breadcrumb], ...], Literal['agent', 'player', 'mixed'] | None]:
        """Build immutable timestamped breadcrumbs from fresh draft crumbs up to `ms` without mutating `_draft`."""
        if not self._draft or ms < self._draft[-1].ms:
            return (), None
        valid = [c for c in self._draft if 0 <= ms - c.ms <= self.MAX_TRAIL_SPAN_MS]
        if len(valid) < 2:
            return (), None
        last = valid[-1]
        if not last.next_keys_ms and (edges or player_trace):
            keys, yaw_dx, ptr, src = _summarize_interval(last.ms, ms, edges, player_trace)
            turn_vp = round(self._accum_turn_right_vp, 3)
            last = replace(
                last, next_keys_ms=list(keys), next_yaw_dx=yaw_dx, camera_turn_vp=turn_vp,
                turn_dir=self._turn_dir(turn_vp), pointer_turned=ptr,
                source=src if (keys or abs(yaw_dx) >= 40 or ptr) else valid[-2].source,
            )
        elif not last.next_keys_ms:
            last = replace(last, source=valid[-2].source)
        crumbs = (*valid[:-1], last)
        t0, sources = crumbs[0].ms, {c.source for c in crumbs}
        trail_src: Literal['agent', 'player', 'mixed'] = (
            'player' if sources == {'player'} else 'agent' if sources == {'agent'} else 'mixed'
        )
        steps = tuple(
            (
                c.ms,
                Breadcrumb(
                    signature=_encode_signature(c.signature), offset_ms=max(0, c.ms - t0),
                    next_keys_ms=list(c.next_keys_ms), next_yaw_dx=c.next_yaw_dx,
                    camera_turn_vp=c.camera_turn_vp, turn_dir=c.turn_dir,
                    pointer_turned=c.pointer_turned, source=c.source,
                ),
            )
            for c in crumbs
        )
        return steps, trail_src

    def _track_candidate_entry(
        self, ms: int, edges, player_trace, *,
        resource_present: bool | None, observation_lost: bool, continuous: bool,
    ) -> None:
        if resource_present is None:
            return
        entry = self._candidate_entry
        if resource_present:
            self._absence.clear()
            if entry is not None:
                entry.note_present(ms, continuous=continuous)
            elif not self._saw_resource_absent:
                self._saw_resource_present = True
            else:
                steps, _ = self._build_trail_steps(ms, edges, player_trace)
                self._candidate_entry = _CandidateEntry(ms, steps, ms)
            return
        if entry is not None:
            if entry.expired_on_absence(ms, continuous=continuous, observation_lost=observation_lost):
                self._candidate_entry = None
            return
        if not self._saw_resource_absent and (
            not self._saw_resource_present
            or self._absence.observe(ms, continuous=continuous, observation_lost=observation_lost)
        ):
            self._saw_resource_absent, self._saw_resource_present = True, False
            self._absence.clear()

    def observe(
        self, bgr: np.ndarray, ms: int, edges, player_trace, *,
        in_combat: bool, resource_present: bool | None = None,
        observation_lost: bool = False, segment: int | None = None,
    ) -> SavedTrail | None:
        continuous = (
            self._last_observe_ms is not None
            and self._last_segment == segment
            and 0 < ms - self._last_observe_ms <= CONTINUOUS_GAP_MS
        )
        self._last_observe_ms, self._last_segment = ms, segment

        if in_combat:
            committed = None
            if not self._in_combat:
                if self._candidate_entry is not None:
                    committed = self._candidate_entry.to_trail(ms, self.MAX_TRAIL_SPAN_MS)
                    if committed is not None:
                        self.completed.append(committed)
                else:
                    committed = self.commit('combat_encounter', ms, edges, player_trace)
            self.reset_draft()
            self._in_combat = True
            self._absence.clear()
            return committed

        combat_present = bool(in_combat) if resource_present is None else bool(resource_present)
        if self._in_combat:
            self._accum_turn_right_vp = 0.0
            if combat_present:
                self._absence.clear()
                return None
            if self._absence.observe(ms, continuous=continuous, observation_lost=observation_lost):
                self._in_combat = False
                self._saw_resource_absent = resource_present is not None
                self._saw_resource_present = False
                self._absence.clear()
                self.reset_draft()
            return None

        self._track_candidate_entry(
            ms, edges, player_trace,
            resource_present=resource_present, observation_lost=observation_lost, continuous=continuous,
        )
        if self._draft and ms - self._draft[-1].ms > self.MAX_TRAIL_SPAN_MS:
            self._clear_draft_buffer()
        if ms - self._last_sample_ms < self.INTERVAL_MS:
            return None
        sig = view_signature(bgr)
        if self._draft:
            prev = self._draft[-1]
            keys, yaw_dx, ptr, src = _summarize_interval(prev.ms, ms, edges, player_trace)
            turn_vp = round(self._accum_turn_right_vp, 3)
            if not keys and abs(yaw_dx) < 40 and not ptr and abs(turn_vp) < 0.12:
                return None
            # Reject near-identical views (standing still or pushing against a wall).
            sim, _ = match_signature(prev.signature, sig, max_shift=2)
            if sim >= 0.78 and abs(turn_vp) < 0.25:
                return None
            prev.next_keys_ms, prev.next_yaw_dx = keys, yaw_dx
            prev.camera_turn_vp, prev.turn_dir = turn_vp, self._turn_dir(turn_vp)
            prev.pointer_turned, prev.source = ptr, src
        self._accum_turn_right_vp = 0.0
        self._draft.append(_DraftCrumb(ms=ms, signature=sig, next_keys_ms=[]))
        while len(self._draft) > 1 and ms - self._draft[0].ms > self.MAX_TRAIL_SPAN_MS:
            self._draft.popleft()
        self._last_sample_ms = ms
        return None

    def commit(self, destination: str, ms: int, edges=(), player_trace=None) -> SavedTrail | None:
        steps, trail_src = self._build_trail_steps(ms, edges, player_trace)
        if len(steps) < 2 or trail_src is None:
            self.reset_draft()
            return None
        trail = SavedTrail(destination=destination[:120], source=trail_src, steps=[step for _, step in steps])
        self.completed.append(trail)
        self.reset_draft()
        return trail


class TrailMemory:
    """Lookup persisted visual breadcrumb chains to guide multi-turn navigation."""

    def __init__(self, trails: list[SavedTrail] | None = None) -> None:
        self._entries: list[tuple[SavedTrail, list[np.ndarray]]] = []
        for trail in (trails or ()):
            self.add(trail)

    def add(self, trail: SavedTrail, *, max_trails: int = 6) -> None:
        decoded = [_decode_signature(step.signature) for step in trail.steps]
        # Replace an older trail to the same destination from the same source, or prepend newest.
        self._entries = [
            (t, s) for (t, s) in self._entries
            if not (t.destination == trail.destination and t.source == trail.source)
        ]
        self._entries.insert(0, (trail, decoded))
        del self._entries[max_trails:]

    def export_records(self, limit: int = 6) -> list[SavedTrail]:
        return [trail for trail, _ in self._entries[:limit]]

    def lookup(self, current_sig: np.ndarray, *, limit: int = 2) -> list[dict]:
        matches: list[tuple[float, dict]] = []
        cols = current_sig.shape[2]
        for trail, sigs in self._entries:
            best_score, best_idx, best_shift = 0.0, -1, 0
            for idx, sig in enumerate(sigs):
                score, shift = match_signature(sig, current_sig)
                if score > best_score:
                    best_score, best_idx, best_shift = score, idx, shift
            if best_idx < 0:
                continue
            step = trail.steps[best_idx]
            row: dict = dict(
                destination=trail.destination, step=f'{best_idx + 1}/{len(trail.steps)}',
                remaining_hops=len(trail.steps) - 1 - best_idx,
                similarity=round(best_score, 3), source=step.source,
            )
            if best_shift:
                row['camera_align_x'] = round(best_shift / cols, 3)
                row['turn_to_align'] = 'right' if best_shift > 0 else 'left'
            else:
                row['turn_to_align'] = 'straight'
            if step.next_keys_ms:
                row['next_keys_ms'] = [[k, ms] for k, ms in step.next_keys_ms]
            if step.turn_dir != 'straight':
                row['then_turn'], row['then_turn_vp'] = step.turn_dir, step.camera_turn_vp
            if step.next_yaw_dx:
                row['next_yaw_dx'] = step.next_yaw_dx
            if step.pointer_turned:
                row['pointer_turned'] = True
            matches.append((best_score, row))
        matches.sort(key=lambda item: -item[0])
        return [row for _, row in matches[:limit]]
