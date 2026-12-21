"""Continuous game-agnostic visual breadcrumb trails for multi-turn 3D/2D wayfinding.

Samples compact, pixel-free gradient signatures every ~1.8s during active travel
(agent or player-assisted) so fast sprints through multiple corners are captured
without waiting for 10-second Actor decision boundaries. Committed trails provide
read-only visual hop guidance (never executable input replay).
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from typing import Literal

import numpy as np
from pydantic import Field

from ..realtime.policy import Contract
from .route_memory import _decode_signature, _encode_signature, match_signature, view_signature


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


def _summarize_interval(start_ms: int, end_ms: int, edges, player_trace) -> tuple[list[tuple[str, int]], int, bool, Literal['agent', 'player', 'mixed']]:
    """Summarize factual keys held and camera yaw between two breadcrumb timestamps."""
    agent_keys: dict[str, int] = {}
    held_since: dict[str, int] = {}
    yaw_dx = 0
    for e in edges:
        if e.ms > end_ms:
            break
        if e.key == 'move_relative':
            if start_ms <= e.ms <= end_ms:
                yaw_dx += int(e.dx)
            continue
        if e.ms < start_ms:
            if e.down:
                held_since[e.key] = start_ms
            else:
                held_since.pop(e.key, None)
            continue
        if e.down:
            held_since.setdefault(e.key, e.ms)
        else:
            t0 = held_since.pop(e.key, start_ms)
            agent_keys[e.key] = agent_keys.get(e.key, 0) + max(0, e.ms - t0)
    for k, t0 in held_since.items():
        agent_keys[k] = agent_keys.get(k, 0) + max(0, end_ms - t0)

    player_keys: dict[str, int] = {}
    pointer_turned = False
    if player_trace is not None:
        window = player_trace.window(start_ms, end_ms, limit=64)
        if isinstance(window, dict):
            pointer_turned = bool(window.get('pointer_motion_ms'))
            for item in window.get('actions') or ():
                ctrl = item.get('control')
                dur = int(item.get('duration_ms') or 0)
                if ctrl and dur > 0:
                    player_keys[ctrl] = player_keys.get(ctrl, 0) + dur

    has_agent = bool(agent_keys) or abs(yaw_dx) >= 40
    has_player = bool(player_keys) or pointer_turned
    if has_player and has_agent:
        source: Literal['agent', 'player', 'mixed'] = 'mixed'
        merged = dict(player_keys)
        for k, v in agent_keys.items():
            merged[k] = max(merged.get(k, 0), v)
    elif has_player:
        source = 'player'
        merged = player_keys
    else:
        source = 'agent'
        merged = agent_keys
    top = sorted(((k, int(v)) for k, v in merged.items() if v >= 40), key=lambda kv: -kv[1])[:6]
    return top, yaw_dx, pointer_turned, source


class TrailRecorder:
    """Lightweight capture-thread breadcrumb recorder. Commits trails on combat entry or arrival."""

    INTERVAL_MS = 1800
    MAX_TRAIL_SPAN_MS = 180_000
    MAX_STEPS = 36

    def __init__(self) -> None:
        self._draft: deque[_DraftCrumb] = deque(maxlen=self.MAX_STEPS)
        self._last_sample_ms = -10_000
        self._was_in_combat = False
        self._accum_turn_right_vp = 0.0
        self.completed: list[SavedTrail] = []

    def reset_draft(self) -> None:
        self._draft.clear()
        self._last_sample_ms = -10_000
        self._accum_turn_right_vp = 0.0

    def observe_camera(self, camera_dx_frac: float | None) -> None:
        """Integrate RANSAC background horizontal shift (-dx = camera turned right in viewport widths)."""
        if camera_dx_frac is not None and abs(camera_dx_frac) >= 0.002:
            self._accum_turn_right_vp += -float(camera_dx_frac)

    @staticmethod
    def _turn_dir(turn_right_vp: float) -> Literal['left', 'right', 'straight']:
        if turn_right_vp >= 0.12:
            return 'right'
        if turn_right_vp <= -0.12:
            return 'left'
        return 'straight'

    def observe(self, bgr: np.ndarray, ms: int, edges, player_trace, *, in_combat: bool) -> SavedTrail | None:
        if in_combat:
            committed = None
            if not self._was_in_combat and len(self._draft) >= 2:
                committed = self.commit('combat_encounter', ms, edges, player_trace)
            self._was_in_combat = True
            self._accum_turn_right_vp = 0.0
            return committed
        self._was_in_combat = False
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
            prev.next_keys_ms = keys
            prev.next_yaw_dx = yaw_dx
            prev.camera_turn_vp = turn_vp
            prev.turn_dir = self._turn_dir(turn_vp)
            prev.pointer_turned = ptr
            prev.source = src
        self._accum_turn_right_vp = 0.0
        self._draft.append(_DraftCrumb(ms=ms, signature=sig, next_keys_ms=[]))
        while len(self._draft) > 2 and ms - self._draft[0].ms > self.MAX_TRAIL_SPAN_MS:
            self._draft.popleft()
        self._last_sample_ms = ms
        return None

    def commit(self, destination: str, ms: int, edges=(), player_trace=None) -> SavedTrail | None:
        if len(self._draft) < 2:
            self._draft.clear()
            return None
        last = self._draft[-1]
        if not last.next_keys_ms and (edges or player_trace):
            keys, yaw_dx, ptr, src = _summarize_interval(last.ms, ms, edges, player_trace)
            turn_vp = round(self._accum_turn_right_vp, 3)
            last.next_keys_ms = keys
            last.next_yaw_dx = yaw_dx
            last.camera_turn_vp = turn_vp
            last.turn_dir = self._turn_dir(turn_vp)
            last.pointer_turned = ptr
            last.source = src
        t0 = self._draft[0].ms
        sources = {c.source for c in self._draft}
        trail_src: Literal['agent', 'player', 'mixed'] = (
            'player' if sources == {'player'} else 'agent' if sources == {'agent'} else 'mixed'
        )
        steps = [
            Breadcrumb(
                signature=_encode_signature(c.signature),
                offset_ms=max(0, c.ms - t0),
                next_keys_ms=list(c.next_keys_ms),
                next_yaw_dx=c.next_yaw_dx,
                camera_turn_vp=c.camera_turn_vp,
                turn_dir=c.turn_dir,
                pointer_turned=c.pointer_turned,
                source=c.source,
            )
            for c in self._draft
        ]
        trail = SavedTrail(destination=destination[:120], source=trail_src, steps=steps)
        self.completed.append(trail)
        self._draft.clear()
        self._accum_turn_right_vp = 0.0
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
            best_score = 0.0
            best_idx = -1
            best_shift = 0
            for idx, sig in enumerate(sigs):
                score, shift = match_signature(sig, current_sig)
                if score > best_score:
                    best_score = score
                    best_idx = idx
                    best_shift = shift
            if best_idx < 0:
                continue
            step = trail.steps[best_idx]
            row: dict = dict(
                destination=trail.destination,
                step=f'{best_idx + 1}/{len(trail.steps)}',
                remaining_hops=len(trail.steps) - 1 - best_idx,
                similarity=round(best_score, 3),
                source=step.source,
            )
            if best_shift:
                row['camera_align_x'] = round(best_shift / cols, 3)
                row['turn_to_align'] = 'right' if best_shift > 0 else 'left'
            else:
                row['turn_to_align'] = 'straight'
            if step.next_keys_ms:
                row['next_keys_ms'] = [[k, ms] for k, ms in step.next_keys_ms]
            if step.turn_dir != 'straight':
                row['then_turn'] = step.turn_dir
                row['then_turn_vp'] = step.camera_turn_vp
            if step.next_yaw_dx:
                row['next_yaw_dx'] = step.next_yaw_dx
            if step.pointer_turned:
                row['pointer_turned'] = True
            matches.append((best_score, row))
        matches.sort(key=lambda item: -item[0])
        return [row for _, row in matches[:limit]]
