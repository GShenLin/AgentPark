"""Retention ledger and isolated clip/window pins for off-path shadow rule validation."""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field, replace
from typing import Callable, Iterable
import weakref

import numpy as np

from ...realtime.anticipation import Prediction, Predictor, Rule
from ...realtime.resource_signal import Loss
from ...realtime.temporal_pattern import SequenceBank
from ...realtime.trajectory import Motion
from ...realtime.visual_pattern import FrameView
from .recording_types import Clip


@dataclass(frozen=True)
class FrameJob:
    seq: int
    ms: int
    segment: int
    pixels: np.ndarray | None
    motion: Motion
    loss: Loss | None


@dataclass(frozen=True)
class SyncJob:
    rules: dict[int, Rule]


def build_shared_frame_view(
    pixels: np.ndarray,
    ms: int,
    motion: Motion,
    predictors: tuple[tuple[int, Predictor], ...],
    sequences: SequenceBank,
) -> FrameView:
    """Create a FrameView enabling gray/HSV sharing only when multiple non-transition rules need it."""
    share_gray = sum(
        1 for _, p in predictors
        if p.reader.transition is None and p.reader.pattern.design.method == 'pose'
    ) > 1
    share_hsv = sum(
        1 for _, p in predictors
        if p.reader.transition is None and p.reader.pattern.design.method == 'color_cluster'
    ) > 1
    return FrameView(pixels, ms, motion, sequences=sequences, share_gray=share_gray, share_hsv=share_hsv)


def active_transition_hues(rules: Iterable[Rule]) -> set[int | None]:
    return {rule.pattern.design.hue for rule in rules if rule.pattern.transition is not None}


def trim_expired_jobs(
    queue: deque[FrameJob | SyncJob],
    floor: int,
    is_pinned: Callable[[int], bool],
) -> tuple[deque[FrameJob | SyncJob], int]:
    """Drop queued frame jobs below floor only when their entire segment is unreferenced."""
    needed_segments = {
        item.segment for item in queue
        if isinstance(item, FrameJob) and (item.seq >= floor or is_pinned(item.seq))
    }
    kept: deque[FrameJob | SyncJob] = deque()
    dropped = 0
    for item in queue:
        if (
            isinstance(item, FrameJob)
            and item.seq < floor
            and item.segment not in needed_segments
            and not is_pinned(item.seq)
        ):
            dropped += 1
            continue
        kept.append(item)
    return kept, dropped


def sort_dedupe_predictions(predictions: Iterable[Prediction]) -> tuple[Prediction, ...]:
    """Return stably ordered, deduplicated predictions keyed by (frame, at_ms, rule)."""
    unique: dict[tuple[int, int, int], Prediction] = {}
    for pred in predictions:
        key = (pred.rule, pred.frame, pred.at_ms)
        if key not in unique:
            unique[key] = pred
    return tuple(sorted(unique.values(), key=lambda p: (p.frame, p.at_ms, p.rule)))


class ClipEvidencePin:
    """Strong handle attached to a Clip (and propagated across Clip.after slices)."""
    __slots__ = ('pin_id', '__weakref__')

    def __init__(self, pin_id: int):
        self.pin_id = pin_id


@dataclass
class PinnedRange:
    """Isolated shadow coverage and hits for a held clip or pending window."""
    first_frame: int
    last_frame: int
    covered: dict[int, tuple[int, ...]] = field(default_factory=dict)
    predictions: list[Prediction] = field(default_factory=list)
    hits_by_frame: dict[int, tuple[Prediction, ...]] = field(default_factory=dict)

    def record(self, seq: int, covered: tuple[int, ...], hits: tuple[Prediction, ...]) -> None:
        if not (self.first_frame <= seq <= self.last_frame):
            return
        self.covered[seq] = covered
        if hits:
            self.predictions.extend(hits)
            self.hits_by_frame[seq] = hits

    def advance_min(self, min_frame: int) -> None:
        if min_frame <= self.first_frame:
            return
        self.first_frame = min_frame
        for frame_id in [k for k in self.covered if k < min_frame]:
            del self.covered[frame_id]
        for frame_id in [k for k in self.hits_by_frame if k < min_frame]:
            del self.hits_by_frame[frame_id]
        if self.predictions:
            self.predictions = [p for p in self.predictions if p.frame >= min_frame]


class ShadowLedger:
    """Track retained shadow coverage/predictions alongside isolated held-clip pins.

    Caller must synchronize all calls under the owning ShadowValidator condition lock.
    """

    def __init__(self, release_clip: Callable[[int], None]):
        self._release_clip = release_clip
        self.covered: dict[int, tuple[int, ...]] = {}
        self.predictions: deque[Prediction] = deque()
        self.hits_by_frame: dict[int, tuple[Prediction, ...]] = {}
        self.pending_hits: deque[Prediction] = deque()
        self.pinned_clips: dict[int, PinnedRange] = {}
        self.pinned_windows: dict[int, PinnedRange] = {}
        self._next_clip_pin = 1
        self._next_window_pin = 1
        self.min_retained_frame = -1

    @property
    def has_data(self) -> bool:
        return bool(
            self.covered or self.predictions or self.pending_hits
            or self.pinned_clips or self.pinned_windows
        )

    def record(self, seq: int, covered: tuple[int, ...], hits: tuple[Prediction, ...]) -> None:
        if seq >= self.min_retained_frame:
            self.covered[seq] = covered
            if hits:
                self.predictions.extend(hits)
                self.hits_by_frame[seq] = hits
        if hits:
            self.pending_hits.extend(hits)
        for pin in self.pinned_clips.values():
            pin.record(seq, covered, hits)
        for pin in self.pinned_windows.values():
            pin.record(seq, covered, hits)

    def drain_predictions(self) -> tuple[Prediction, ...]:
        if not self.pending_hits:
            return ()
        hits = tuple(self.pending_hits)
        self.pending_hits.clear()
        return hits

    def _create_pin(self, first_frame: int, last_frame: int) -> PinnedRange:
        covered = {f: ids for f, ids in self.covered.items() if first_frame <= f <= last_frame}
        preds = [p for p in self.predictions if first_frame <= p.frame <= last_frame]
        hits_by_frame = {f: hs for f, hs in self.hits_by_frame.items() if first_frame <= f <= last_frame}
        return PinnedRange(first_frame, last_frame, covered, preds, hits_by_frame)

    def pin_window(self, first_frame: int, last_frame: int) -> int:
        token = self._next_window_pin
        self._next_window_pin += 1
        self.pinned_windows[token] = self._create_pin(first_frame, last_frame)
        return token

    def expand_window_pin(self, token: int, last_frame: int) -> None:
        pin = self.pinned_windows.get(token)
        if pin is not None and last_frame > pin.last_frame:
            pin.last_frame = last_frame

    def advance_window_pin(self, token: int, min_frame: int) -> None:
        pin = self.pinned_windows.get(token)
        if pin is not None:
            pin.advance_min(min_frame)

    def release_window_pin(self, token: int) -> None:
        self.pinned_windows.pop(token, None)

    def release_clip_pin(self, pin_id: int) -> None:
        self.pinned_clips.pop(pin_id, None)

    def pin_manual(self, first_frame: int, last_frame: int) -> tuple[int, PinnedRange]:
        pin_id = self._next_clip_pin
        self._next_clip_pin += 1
        pin = self._create_pin(first_frame, last_frame)
        self.pinned_clips[pin_id] = pin
        return pin_id, pin

    def clip_pin_for(self, clip: Clip) -> PinnedRange | None:
        handle = getattr(clip, '_shadow_pin', None)
        if isinstance(handle, ClipEvidencePin):
            return self.pinned_clips.get(handle.pin_id)
        return None

    def ensure_clip_pin(self, clip: Clip) -> tuple[ClipEvidencePin, PinnedRange]:
        existing_handle = getattr(clip, '_shadow_pin', None)
        if isinstance(existing_handle, ClipEvidencePin):
            existing_pin = self.pinned_clips.get(existing_handle.pin_id)
            if existing_pin is not None:
                return existing_handle, existing_pin
        pin_id, pin = self.pin_manual(clip.samples[0].frame, clip.samples[-1].frame)
        handle = ClipEvidencePin(pin_id)
        weakref.finalize(handle, self._release_clip, pin_id)
        object.__setattr__(clip, '_shadow_pin', handle)
        return handle, pin

    def predictions_for_frame(self, frame: int, *, window_token: int | None = None) -> tuple[Prediction, ...]:
        if window_token is not None:
            pin = self.pinned_windows.get(window_token)
            if pin is not None and frame in pin.hits_by_frame:
                return pin.hits_by_frame[frame]
        return self.hits_by_frame.get(frame, ())

    def is_frame_pinned(self, seq: int) -> bool:
        for pin in self.pinned_clips.values():
            if pin.first_frame <= seq <= pin.last_frame:
                return True
        for pin in self.pinned_windows.values():
            if pin.first_frame <= seq <= pin.last_frame:
                return True
        return False

    def trim(self, min_frame: int) -> None:
        if min_frame > self.min_retained_frame:
            self.min_retained_frame = min_frame
        for frame_id in [k for k in self.covered if k < self.min_retained_frame]:
            del self.covered[frame_id]
        for frame_id in [k for k in self.hits_by_frame if k < self.min_retained_frame]:
            del self.hits_by_frame[frame_id]
        while self.predictions and self.predictions[0].frame < self.min_retained_frame:
            self.predictions.popleft()

    def build_merged_clip(self, clip: Clip, *, pin: PinnedRange | None, bounded: bool) -> Clip:
        covered_src = pin.covered if pin is not None else self.covered
        preds_src = pin.predictions if pin is not None else self.predictions
        if not covered_src and not preds_src:
            ordered = sort_dedupe_predictions(clip.predictions)
            return replace(clip, predictions=ordered) if ordered != clip.predictions else clip
        first_frame = clip.samples[0].frame
        last_frame = clip.samples[-1].frame
        first_ms = clip.samples[0].ms
        last_ms = clip.samples[-1].ms
        changed_samples = False
        merged_samples = []
        for sample in clip.samples:
            extra = covered_src.get(sample.frame)
            if extra:
                combined = tuple(dict.fromkeys((*sample.detectors, *extra)))
                if combined != sample.detectors:
                    sample = replace(sample, detectors=combined)
                    changed_samples = True
            merged_samples.append(sample)
        if bounded:
            shadow_preds = [
                p for p in preds_src
                if first_frame <= p.frame <= last_frame and first_ms <= p.at_ms <= last_ms
            ]
        else:
            shadow_preds = [p for p in preds_src if p.frame >= first_frame and p.at_ms >= first_ms]
        all_preds = sort_dedupe_predictions((*clip.predictions, *shadow_preds))
        if not changed_samples and all_preds == clip.predictions:
            return clip
        return replace(
            clip,
            samples=tuple(merged_samples) if changed_samples else clip.samples,
            predictions=all_preds,
        )
