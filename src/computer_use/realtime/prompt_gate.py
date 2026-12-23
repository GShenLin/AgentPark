"""Typed visual prompt precondition and perception-thread verifier for finite one-shot chunks."""
from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Literal

from pydantic import Field, model_validator

from .action_space import LiveDispatchControl
from .key_prompt import LETTERS, Watch, alphabet, candidates
from .policy import Box, Contract
from .visual_pattern import Rectangle

PROMPT_ABSENT_CONFIRMATIONS = 2
PromptGateStatus = Literal['verifying', 'present', 'absent', 'changed']


class ChunkPrompt(Contract):
    """Explicit visual prompt dependency for a finite one-shot drive.chunk.

    Gates only an unstarted finite chunk until fresh perception frames verify that the
    framed single-key prompt is still present. Never auto-presses any key.
    """

    control: LiveDispatchControl = Field(
        description=(
            'Single-character authorized keycap (A-Z or 0-9) whose visible framed prompt must '
            'still be present before this finite chunk starts. Must be used by drive.chunk.'
        ),
    )
    region: Box | None = Field(
        default=None,
        description=(
            'Optional viewport search box in pixels around the observed prompt. '
            'Omit to verify across the full viewport.'
        ),
    )

    @model_validator(mode='after')
    def single_keycap(self):
        if len(self.control) != 1 or self.control.upper() not in LETTERS:
            raise ValueError('chunk_prompt.control must be a single alphanumeric keycap (A-Z or 0-9).')
        return self


@dataclass(frozen=True)
class PromptGateReading:
    """Immutable perception-thread prompt verification reading attached to DriveMatch."""

    generation: int
    control: str
    status: PromptGateStatus
    checks: int
    absent_streak: int
    changed_streak: int
    unreadable_frames: int = 0
    matched_center: tuple[int, int] | None = None
    matched_score: float | None = None
    matched_margin: float | None = None
    observed_controls: tuple[str, ...] = ()
    source_verified: bool | None = None
    source_center: tuple[int, int] | None = None
    source_score: float | None = None

    def to_dict(
        self,
        *,
        source_frame: int | None = None,
        first_absent_frame: int | None = None,
        first_absent_ms: int | None = None,
        confirmed_frame: int | None = None,
        confirmed_ms: int | None = None,
        received_ms: int | None = None,
        observed_ms: int | None = None,
        activated_ms: int | None = None,
    ) -> dict:
        row: dict = {
            'control': self.control,
            'status': self.status,
            'checks': self.checks,
            'absent_streak': self.absent_streak,
            'changed_streak': self.changed_streak,
        }
        if self.unreadable_frames:
            row['unreadable_frames'] = self.unreadable_frames
        if source_frame is not None and source_frame >= 0:
            row['source_frame'] = source_frame
        if self.source_verified is not None:
            row['source_verified'] = self.source_verified
        if self.source_center is not None:
            row['source_center'] = list(self.source_center)
        if self.source_score is not None:
            row['source_score'] = self.source_score
        if self.matched_center is not None:
            row['matched_center'] = list(self.matched_center)
        if self.matched_score is not None:
            row['matched_score'] = self.matched_score
        if self.matched_margin is not None:
            row['matched_margin'] = self.matched_margin
        if self.observed_controls:
            row['observed_controls'] = list(self.observed_controls)
        if first_absent_frame is not None:
            row['first_absent_frame'] = first_absent_frame
        if first_absent_ms is not None:
            row['first_absent_ms'] = first_absent_ms
        if confirmed_frame is not None:
            row['confirmed_frame'] = confirmed_frame
        if observed_ms is not None:
            row['observed_ms'] = observed_ms
        if confirmed_ms is not None:
            row['confirmed_ms'] = confirmed_ms
        if received_ms is not None:
            row['received_ms'] = received_ms
        if activated_ms is not None:
            row['activated_ms'] = activated_ms
        return row


def box_to_rectangle(region: Box | None, area_size: tuple[int, int]) -> Rectangle:
    """Convert an optional viewport pixel Box to thousandths Rectangle for key_prompt.Watch."""
    if region is None:
        return Rectangle(left=0, top=0, right=1000, bottom=1000)
    area_w, area_h = max(1, int(area_size[0])), max(1, int(area_size[1]))
    left = max(0, min(999, math.floor(region.x * 1000 / area_w)))
    top = max(0, min(999, math.floor(region.y * 1000 / area_h)))
    right = max(left + 1, min(1000, math.ceil((region.x + region.width) * 1000 / area_w)))
    bottom = max(top + 1, min(1000, math.ceil((region.y + region.height) * 1000 / area_h)))
    return Rectangle(left=left, top=top, right=right, bottom=bottom)


def scan_prompt_frame(bgr, watch: Watch) -> tuple[tuple[tuple[int, int], float, float] | None, tuple[str, ...]]:
    """Run key_prompt.candidates once on one frame, collapsing duplicate contours on that frame."""
    other_scores: dict[str, float] = {}

    def on_other(letter: str, _center, score: float) -> None:
        prev = other_scores.get(letter)
        if prev is None or score > prev:
            other_scores[letter] = float(score)

    best = max(candidates(bgr, watch, report_other=on_other), key=lambda item: item[2], default=None)
    matched = (best[1], float(best[2]), float(best[3])) if best is not None else None
    others = tuple(sorted(other_scores))
    return matched, others


class PromptGateDetector:
    """Per-policy perception-thread verifier for a declared ChunkPrompt precondition.

    Must only be constructed in DriveDetector.prepare() and stepped in DriveDetector.detect(),
    never on the 125Hz main input writer thread.
    """

    def __init__(
        self,
        spec: ChunkPrompt,
        *,
        area_size: tuple[int, int],
        source_frame: int = -1,
        source_bgr=None,
        confirmations: int = PROMPT_ABSENT_CONFIRMATIONS,
    ) -> None:
        if confirmations < 2:
            raise ValueError('Require at least 2 distinct fresh frames to confirm prompt absence.')
        self.spec = spec
        self.source_frame = int(source_frame)
        self.confirmations = int(confirmations)
        self._watch = Watch(spec.control, box_to_rectangle(spec.region, area_size), 0, self.source_frame)
        # Warm font templates off the capture/writer hot path.
        alphabet()
        self.source_verified: bool | None = None
        self.source_center: tuple[int, int] | None = None
        self.source_score: float | None = None
        if source_bgr is not None and getattr(source_bgr, 'ndim', 0) >= 2 and min(source_bgr.shape[:2]) >= 11:
            matched, _ = scan_prompt_frame(source_bgr, self._watch)
            self.source_verified = matched is not None
            if matched is not None:
                self.source_center = matched[0]
                self.source_score = round(matched[1], 4)
        self._checks = 0
        self._absent_streak = 0
        self._changed_streak = 0
        self._unreadable_frames = 0
        self._last_frame: int | None = None
        self._settled = False
        self._last_reading: PromptGateReading | None = None

    @property
    def settled(self) -> bool:
        return self._settled

    @property
    def last_reading(self) -> PromptGateReading | None:
        return self._last_reading

    def settle(self) -> None:
        """Stop further scanning once the gated chunk starts pressing or terminates."""
        self._settled = True

    def _snapshot(self, generation: int, *, status: PromptGateStatus = 'verifying') -> PromptGateReading:
        return PromptGateReading(
            generation=generation,
            control=self.spec.control,
            status=status,
            checks=self._checks,
            absent_streak=self._absent_streak,
            changed_streak=self._changed_streak,
            unreadable_frames=self._unreadable_frames,
            source_verified=self.source_verified,
            source_center=self.source_center,
            source_score=self.source_score,
        )

    def observe(self, prompt_bgr, *, generation: int, frame: int | None = None) -> PromptGateReading:
        if frame is not None:
            if self.source_frame >= 0 and frame <= self.source_frame:
                return self._snapshot(generation, status='verifying')
            if self._last_frame is not None and frame <= self._last_frame:
                if self._last_reading is not None and self._last_reading.generation == generation:
                    return self._last_reading
                return self._snapshot(generation, status='verifying')
        if self._settled and self._last_reading is not None and self._last_reading.generation == generation:
            return self._last_reading
        if prompt_bgr is None or getattr(prompt_bgr, 'ndim', 0) < 2 or min(prompt_bgr.shape[:2]) < 11:
            if frame is not None:
                self._last_frame = frame
            self._unreadable_frames += 1
            reading = self._snapshot(generation, status='verifying')
            self._last_reading = reading
            return reading

        if frame is not None:
            self._last_frame = frame
        matched, others = scan_prompt_frame(prompt_bgr, self._watch)
        self._checks += 1
        if matched is not None:
            self._absent_streak = 0
            self._changed_streak = 0
            reading = PromptGateReading(
                generation=generation,
                control=self.spec.control,
                status='present',
                checks=self._checks,
                absent_streak=0,
                changed_streak=0,
                unreadable_frames=self._unreadable_frames,
                matched_center=matched[0],
                matched_score=round(matched[1], 4),
                matched_margin=round(matched[2], 4),
                observed_controls=others,
                source_verified=self.source_verified,
                source_center=self.source_center,
                source_score=self.source_score,
            )
            self._last_reading = reading
            return reading

        self._absent_streak += 1
        self._changed_streak = self._changed_streak + 1 if others else 0
        if self._absent_streak >= self.confirmations:
            status: PromptGateStatus = 'changed' if self._changed_streak >= self.confirmations else 'absent'
            self._settled = True
        else:
            status = 'verifying'
        reading = PromptGateReading(
            generation=generation,
            control=self.spec.control,
            status=status,
            checks=self._checks,
            absent_streak=self._absent_streak,
            changed_streak=self._changed_streak,
            unreadable_frames=self._unreadable_frames,
            observed_controls=others,
            source_verified=self.source_verified,
            source_center=self.source_center,
            source_score=self.source_score,
        )
        self._last_reading = reading
        return reading
