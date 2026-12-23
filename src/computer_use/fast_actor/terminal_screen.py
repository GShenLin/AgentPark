"""Application-scoped, pixel-free visual watcher for previously verified terminal screens.

Reuses compact gradient-histogram signatures from route_memory (no raw pixels, no colors,
no game-specific text/coordinates) to detect stable re-appearance of a formally verified
terminal screen and trigger stale-action invalidation + fresh visual re-observation.
Never concludes victory/defeat or forbids fresh Actor decisions.
"""
from __future__ import annotations

import base64
import binascii
from dataclasses import dataclass
from typing import Literal, Sequence

import cv2
import numpy as np
from pydantic import Field, model_validator

from ..realtime.combat_observation import (
    CONTINUOUS_GAP_MS,
    VISIBLE_CONFIRM_FRAMES,
    VISIBLE_CONFIRM_MS,
)
from ..realtime.policy import Contract
from .route_memory import _encode_signature, match_signature, view_signature

MAX_TERMINAL_SCREENS = 8
_SIGNATURE_SHAPE = (8, 12, 20)
_SIGNATURE_BYTES = 8 * 12 * 20
# Exact unit-norm boundary of view_signature: structured frames saturate norm=1.0 while
# blank, pure-black, uniform-tint, and low-contrast dark-noise frames remain below 1.0.
_MIN_SIGNATURE_NORM = 0.99
# Each spatial tile has 8 zero-mean orientation bins quantized by round(); max |sum| <= 8 * 0.5 = 4.
_MAX_TILE_MEAN_QUANT_ERR = 4
_DEDUP_SIMILARITY = 0.90

VerifiedTerminalState = Literal['visible_defeat']
TerminalTransition = Literal['entered', 'exited']


def _validate_terminal_signature_i32(raw_i32: np.ndarray) -> tuple[np.ndarray | None, str | None]:
    """Validate a quantized int8 terminal signature against peak, zero-mean, energy, and spatial distribution contracts."""
    if int(raw_i32.min()) < -127:
        return None, 'Terminal screen signature contains out-of-range int8 value (-128).'
    if int(np.max(np.abs(raw_i32))) != 127:
        return None, 'Terminal screen signature is not peak-normalized to int8 amplitude 127.'
    if int(np.max(np.abs(raw_i32.sum(axis=0)))) > _MAX_TILE_MEAN_QUANT_ERR:
        return None, (
            'Terminal screen signature violates per-tile zero-mean orientation gradient distribution.'
        )
    arr = raw_i32.astype(np.float32)
    norm = float(np.linalg.norm(arr))
    if not np.isfinite(norm) or norm <= 1e-6:
        return None, 'Terminal screen signature has zero or non-finite energy.'
    sig = arr / norm
    if match_signature(sig, sig, max_shift=0)[0] < _MIN_SIGNATURE_NORM:
        return None, (
            'Terminal screen signature fails distributed spatial gradient self-match '
            '(degenerate or localized pattern).'
        )
    return sig, None


def decode_terminal_signature(encoded: str) -> np.ndarray:
    """Strictly decode and validate a persisted terminal signature. Raises ValueError on corruption."""
    if not isinstance(encoded, str) or not encoded:
        raise ValueError('Terminal screen signature must be a non-empty ASCII base64 string.')
    try:
        ascii_bytes = encoded.encode('ascii')
    except UnicodeEncodeError as exc:
        raise ValueError('Terminal screen signature must be valid ASCII base64.') from exc
    try:
        raw_bytes = base64.b64decode(ascii_bytes, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError('Terminal screen signature is not valid base64.') from exc
    if len(raw_bytes) != _SIGNATURE_BYTES:
        raise ValueError(
            f'Terminal screen signature must decode to {_SIGNATURE_BYTES} int8 values '
            f'for shape {_SIGNATURE_SHAPE}, got {len(raw_bytes)} bytes.'
        )
    raw_i32 = np.frombuffer(raw_bytes, dtype=np.int8).astype(np.int32).reshape(_SIGNATURE_SHAPE)
    sig, err = _validate_terminal_signature_i32(raw_i32)
    if err is not None:
        raise ValueError(err)
    return sig


class TerminalScreen(Contract):
    """Compact persisted signature of a formally verified terminal screen (no raw pixels)."""

    signature: str = Field(min_length=64, max_length=4096)
    state: VerifiedTerminalState = 'visible_defeat'
    source_attempt: int | None = Field(default=None, ge=1)

    @model_validator(mode='after')
    def valid_signature(self) -> TerminalScreen:
        decode_terminal_signature(self.signature)
        return self


@dataclass(frozen=True)
class TerminalScreenMatch:
    """Stable entry into or recovery out of a previously verified terminal screen."""

    frame: int
    ms: int
    onset_frame: int
    onset_ms: int
    duration_ms: int
    matched_frames: int
    score: float
    state: str
    transition: TerminalTransition = 'entered'


def extract_terminal_signature(bgr: np.ndarray) -> np.ndarray | None:
    """Extract a normalized gradient signature, rejecting blank/black/localized screens."""
    if bgr is None or not isinstance(bgr, np.ndarray) or bgr.size == 0 or bgr.ndim < 2:
        return None
    if min(bgr.shape[:2]) < 16:
        return None
    sig = view_signature(bgr)
    if float(np.linalg.norm(sig)) < _MIN_SIGNATURE_NORM:
        return None
    # Enforce stock match_signature's >=3 spatial quadrant requirement on self-match.
    if match_signature(sig, sig, max_shift=0)[0] < _MIN_SIGNATURE_NORM:
        return None
    return sig


def build_terminal_screen(
    jpeg: bytes,
    *,
    state: VerifiedTerminalState = 'visible_defeat',
    source_attempt: int | None = None,
) -> TerminalScreen | None:
    """Build a compact TerminalScreen record from verified episode JPEG bytes."""
    if not jpeg:
        return None
    arr = np.frombuffer(jpeg, dtype=np.uint8)
    bgr = cv2.imdecode(arr, cv2.IMREAD_COLOR)
    if bgr is None:
        return None
    sig = extract_terminal_signature(bgr)
    if sig is None:
        return None
    encoded = _encode_signature(sig)
    raw_i32 = np.frombuffer(base64.b64decode(encoded), dtype=np.int8).astype(np.int32).reshape(_SIGNATURE_SHAPE)
    persisted, _ = _validate_terminal_signature_i32(raw_i32)
    if persisted is None:
        return None
    return TerminalScreen(
        signature=encoded,
        state=state,
        source_attempt=source_attempt,
    )


def merge_terminal_screens(
    existing: Sequence[TerminalScreen],
    candidate: TerminalScreen,
    *,
    limit: int = MAX_TERMINAL_SCREENS,
) -> list[TerminalScreen]:
    """Prepend a newly verified terminal screen while deduplicating near-identical entries."""
    cand_sig = decode_terminal_signature(candidate.signature)
    kept: list[TerminalScreen] = [candidate]
    for item in existing:
        if len(kept) >= limit:
            break
        old_sig = decode_terminal_signature(item.signature)
        if item.state == candidate.state and match_signature(cand_sig, old_sig, max_shift=0)[0] >= _DEDUP_SIMILARITY:
            continue
        kept.append(item)
    return kept[:limit]


class TerminalScreenWatcher:
    """Detect stable re-appearance of previously verified terminal screens for this application.

    Invariants:
    - Zero cost when no verified terminal screen references exist for this application.
    - Uses stock zero-shift view_signature + match_signature (no custom thresholds or game rules).
    - Rejects black/uniform/dark-noise/localized screens: non-informative frames interrupt
      candidate streaks without unlatching an active terminal screen or serving as an initial
      non-terminal gameplay prelude.
    - Latches once per confirmed appearance so fresh post-detection Actor decisions are never
      blocked or re-invalidated; unlatches only after continuous informative non-matching frames
      confirm the screen genuinely returned to a different scene.
    - If an episode begins already displaying a verified terminal screen (optionally preceded by
      black/uniform frames), latches silently without falsely invalidating the opening observation.
    """

    def __init__(
        self,
        screens: Sequence[TerminalScreen] = (),
        *,
        continuous_gap_ms: int = CONTINUOUS_GAP_MS,
        confirm_frames: int = VISIBLE_CONFIRM_FRAMES,
        confirm_ms: int = VISIBLE_CONFIRM_MS,
        clear_frames: int = VISIBLE_CONFIRM_FRAMES,
        clear_ms: int = VISIBLE_CONFIRM_MS,
    ) -> None:
        self._refs: tuple[tuple[str, np.ndarray], ...] = tuple(
            (item.state, decode_terminal_signature(item.signature))
            for item in screens
        )
        self.continuous_gap_ms = continuous_gap_ms
        self.confirm_frames = confirm_frames
        self.confirm_ms = confirm_ms
        self.clear_frames = clear_frames
        self.clear_ms = clear_ms

        self._segment: int | None = None
        self._last_ms: int | None = None
        self._saw_non_terminal = False
        self._latched = False
        self._latched_state: str | None = None

        self._match_ref_idx: int | None = None
        self._match_since_frame: int | None = None
        self._match_since_ms: int | None = None
        self._match_frames = 0

        self._clear_since_frame: int | None = None
        self._clear_since_ms: int | None = None
        self._clear_frames = 0

    @property
    def has_references(self) -> bool:
        return bool(self._refs)

    @property
    def reference_count(self) -> int:
        return len(self._refs)

    @property
    def is_active(self) -> bool:
        return self._latched

    def _clear_match_streak(self) -> None:
        self._match_ref_idx = None
        self._match_since_frame = None
        self._match_since_ms = None
        self._match_frames = 0

    def _clear_recovery_streak(self) -> None:
        self._clear_since_frame = None
        self._clear_since_ms = None
        self._clear_frames = 0

    def on_discontinuity(self) -> None:
        """Break streak continuity across capture gaps, focus pauses, or segment boundaries.

        Preserves `_latched` and `_saw_non_terminal` so a brief capture stutter on the same
        terminal screen never triggers duplicate invalidations, and a gap before a terminal
        transition never erases earlier non-terminal gameplay.
        """
        self._last_ms = None
        self._clear_match_streak()
        self._clear_recovery_streak()

    def _best_match(self, sig: np.ndarray, *, preferred_ref_idx: int | None = None) -> tuple[int | None, float]:
        # Prefer continuing the active matched reference if it still passes stock zero-shift matching.
        pref = self._match_ref_idx if preferred_ref_idx is None else preferred_ref_idx
        if pref is not None and 0 <= pref < len(self._refs):
            score, _ = match_signature(self._refs[pref][1], sig, max_shift=0)
            if score > 0.0:
                return pref, score
        best_idx: int | None = None
        best_score = 0.0
        for idx, (_, ref_sig) in enumerate(self._refs):
            score, _ = match_signature(ref_sig, sig, max_shift=0)
            if score > best_score:
                best_idx, best_score = idx, score
        return best_idx, best_score

    def inspect_frame(self, bgr: np.ndarray, *, preferred_ref_idx: int | None = None) -> tuple[bool, int | None, float]:
        """Pure lock-free vision evaluation; never mutates watcher state."""
        if not self._refs:
            return False, None, 0.0
        sig = extract_terminal_signature(bgr)
        if sig is None:
            return False, None, 0.0
        best_idx, best_score = self._best_match(sig, preferred_ref_idx=preferred_ref_idx)
        return True, best_idx, best_score

    def advance(self, frame: int, ms: int, segment: int, *,
                informative: bool, best_idx: int | None, best_score: float) -> TerminalScreenMatch | None:
        """Fast scalar state-machine transition; safe to run atomically under engine.condition."""
        if not self._refs:
            return None
        continuous = (
            self._segment == segment
            and self._last_ms is not None
            and 0 < ms - self._last_ms <= self.continuous_gap_ms
        )
        if not continuous and self._last_ms is not None:
            self.on_discontinuity()
        self._segment = segment
        self._last_ms = ms

        if not informative:
            # Non-informative frame (black, uniform tint, dark noise, or localized flash):
            # interrupt in-progress streaks, but never unlatch or establish an initial prelude.
            self._clear_match_streak()
            self._clear_recovery_streak()
            return None

        if self._latched:
            if best_idx is not None:
                self._latched_state = self._refs[best_idx][0]
                self._clear_recovery_streak()
                return None
            if self._clear_since_ms is None:
                self._clear_since_frame = frame
                self._clear_since_ms = ms
                self._clear_frames = 1
            else:
                self._clear_frames += 1
            duration = ms - self._clear_since_ms
            if self._clear_frames >= self.clear_frames and duration >= self.clear_ms:
                event = TerminalScreenMatch(
                    frame=frame,
                    ms=ms,
                    onset_frame=self._clear_since_frame,
                    onset_ms=self._clear_since_ms,
                    duration_ms=duration,
                    matched_frames=self._clear_frames,
                    score=round(best_score, 4),
                    state=self._latched_state or self._refs[0][0],
                    transition='exited',
                )
                self._latched = False
                self._latched_state = None
                self._saw_non_terminal = True
                self._clear_recovery_streak()
                return event
            return None

        if best_idx is None:
            self._clear_match_streak()
            self._saw_non_terminal = True
            return None

        if self._match_ref_idx != best_idx or self._match_since_ms is None:
            self._match_ref_idx = best_idx
            self._match_since_frame = frame
            self._match_since_ms = ms
            self._match_frames = 1
        else:
            self._match_frames += 1

        duration = ms - self._match_since_ms
        if self._match_frames >= self.confirm_frames and duration >= self.confirm_ms:
            event = TerminalScreenMatch(
                frame=frame,
                ms=ms,
                onset_frame=self._match_since_frame,
                onset_ms=self._match_since_ms,
                duration_ms=duration,
                matched_frames=self._match_frames,
                score=round(best_score, 4),
                state=self._refs[best_idx][0],
                transition='entered',
            )
            self._latched = True
            self._latched_state = self._refs[best_idx][0]
            self._clear_match_streak()
            self._clear_recovery_streak()
            if not self._saw_non_terminal:
                return None
            return event
        return None

    def observe(
        self,
        frame: int,
        ms: int,
        segment: int,
        bgr: np.ndarray,
    ) -> TerminalScreenMatch | None:
        if not self._refs:
            return None
        informative, best_idx, best_score = self.inspect_frame(bgr, preferred_ref_idx=self._match_ref_idx)
        return self.advance(
            frame, ms, segment, informative=informative, best_idx=best_idx, best_score=best_score,
        )
