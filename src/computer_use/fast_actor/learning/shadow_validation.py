"""Off-path exact validation worker for unvalidated shadow visual rules."""
from __future__ import annotations

from collections import deque
from threading import Condition, Thread
from time import monotonic, perf_counter
from typing import Callable, Iterable

import numpy as np

from src.runtime_cancellation import raise_if_cancel_requested
from ...realtime.anticipation import Prediction, Predictor, Rule
from ...realtime.resource_signal import Loss
from ...realtime.temporal_pattern import SequenceBank
from ...realtime.trajectory import Motion
from .recording_types import Clip
from .shadow_ledger import (
    ClipEvidencePin,
    FrameJob as _FrameJob,
    ShadowLedger,
    SyncJob as _SyncJob,
    active_transition_hues,
    build_shared_frame_view,
    sort_dedupe_predictions,
    trim_expired_jobs,
)

_IDLE_EXIT_S = 1.0


class ShadowValidator:
    """Evaluate unvalidated shadow rules on the exact live frame stream off the real-time input path.

    Preserves raw frame pixels (no JPEG drift), continuous per-segment causal history,
    discontinuity resets, per-frame coverage, isolated held-clip completion, and worker error propagation.
    """

    def __init__(self, rules: Iterable[Rule] = (), *, on_caught_up: Callable[[], None] | None = None):
        initial = {rule.number: rule for rule in rules}
        self._cond = Condition()
        self._on_caught_up = on_caught_up
        self._desired_rules: dict[int, Rule] = dict(initial)
        self._predictors: dict[int, Predictor] = {num: Predictor(rule) for num, rule in initial.items()}
        self._sequences = SequenceBank()
        self._queue: deque[_FrameJob | _SyncJob] = deque()
        self._ledger = ShadowLedger(self._release_clip_pin)
        self._covered = self._ledger.covered
        self._predictions = self._ledger.predictions
        self._pinned_windows = self._ledger.pinned_windows
        self._costs: deque[float] = deque(maxlen=2048)
        self._submitted_frame = -1
        self._completed_frame = -1
        self._abandoned_from: int | None = None
        self._last_segment: int | None = None
        self._processing = False
        self._processing_frame: int | None = None
        self._in_caught_up_hook = False
        self._closed = False
        self._error: BaseException | None = None
        self._thread: Thread | None = None
        self._processed = 0
        self._dropped_expired = 0

    @property
    def active(self) -> bool:
        with self._cond:
            return bool(self._desired_rules)

    @property
    def closed(self) -> bool:
        with self._cond:
            return self._closed

    @property
    def error(self) -> BaseException | None:
        with self._cond:
            return self._error

    @property
    def has_history(self) -> bool:
        with self._cond:
            return self._submitted_frame >= 0 or self._ledger.has_data or self._error is not None

    @property
    def rule_ids(self) -> tuple[int, ...]:
        with self._cond:
            return tuple(self._desired_rules)

    def _raise_if_error_locked(self) -> None:
        if self._error is not None:
            raise self._error

    def _is_caught_up_locked(self) -> bool:
        return not self._queue and not self._processing

    def _earliest_incomplete_locked(self) -> int | None:
        if self._processing_frame is not None:
            return self._processing_frame
        for item in self._queue:
            if isinstance(item, _FrameJob):
                return item.seq
        return None

    def _is_abandoned_locked(self, target_frame: int | None) -> bool:
        if self._abandoned_from is None:
            return False
        return target_frame is None or target_frame >= self._abandoned_from

    def _is_complete_through_locked(self, frame: int) -> bool:
        if self._is_abandoned_locked(frame):
            return False
        earliest = self._earliest_incomplete_locked()
        return earliest is None or frame < earliest

    def is_caught_up(self) -> bool:
        with self._cond:
            self._raise_if_error_locked()
            return self._is_caught_up_locked() and not self._is_abandoned_locked(None)

    def is_complete_through(self, frame: int) -> bool:
        with self._cond:
            self._raise_if_error_locked()
            return self._is_complete_through_locked(frame)

    def _ensure_worker_locked(self) -> None:
        if self._closed or self._error is not None:
            return
        if self._thread is None or not self._thread.is_alive():
            thread = Thread(target=self._run, name='shadow-rule-validator', daemon=True)
            try:
                thread.start()
            except BaseException as exc:
                self._error = exc
                self._thread = None
                self._queue.clear()
                self._cond.notify_all()
                raise
            self._thread = thread

    def _build_next_predictors(self, current: dict[int, Predictor], new_map: dict[int, Rule]) -> dict[int, Predictor]:
        return {
            num: current[num] if num in current else Predictor(rule)
            for num, rule in new_map.items()
        }

    def _release_clip_pin(self, pin_id: int) -> None:
        with self._cond:
            self._ledger.release_clip_pin(pin_id)

    def submit(self, seq: int, ms: int, segment: int, frame: np.ndarray | None,
               motion: Motion, loss: Loss | None, *, owned: bool = False) -> None:
        with self._cond:
            self._raise_if_error_locked()
            if not self._desired_rules:
                return
            if self._closed:
                raise RuntimeError('Shadow validator is closed.')
            needs_pixels = any(
                rule.pattern.design.method in ('color_cluster', 'pose')
                for rule in self._desired_rules.values()
            )
            pixels = None
            if needs_pixels and frame is not None:
                pixels = frame if owned else frame.copy()
            self._queue.append(_FrameJob(seq, ms, segment, pixels, motion, loss))
            self._submitted_frame = seq
            self._ensure_worker_locked()
            self._cond.notify_all()

    def sync_rules(
        self,
        new_rules: Iterable[Rule],
        *,
        promote_ids: frozenset[int] = frozenset(),
        current_segment: int | None = None,
    ) -> tuple[dict[int, Predictor], dict[int | None, tuple[tuple[int, np.ndarray], ...]]]:
        """Update shadow rules atomically without blocking. Transfers causal state only when caught up in same segment."""
        new_map = {rule.number: rule for rule in new_rules}
        promoted: dict[int, Predictor] = {}
        seeded_histories: dict[int | None, tuple[tuple[int, np.ndarray], ...]] = {}
        with self._cond:
            self._raise_if_error_locked()
            if self._is_caught_up_locked():
                # Build new predictors before mutating any state so constructor failure leaves state untouched.
                next_predictors = self._build_next_predictors(self._predictors, new_map)
                same_segment = current_segment is None or self._last_segment == current_segment
                for num in promote_ids:
                    predictor = self._predictors.get(num)
                    if predictor is None:
                        continue
                    if not same_segment:
                        predictor.reset()
                        promoted[num] = predictor
                        continue
                    if predictor.reader.transition is not None:
                        hue = predictor.reader.pattern.design.hue
                        if predictor.reader.transition._seen_frames > 0:
                            hist = self._sequences.snapshot_history(hue)
                            if hist:
                                seeded_histories[hue] = hist
                                predictor.reader.transition.sequence.history = deque(
                                    ((t, p.copy()) for t, p in hist[-2:]), maxlen=2,
                                )
                    promoted[num] = predictor
                self._desired_rules = dict(new_map)
                self._predictors = next_predictors
                self._sequences.prune(active_transition_hues(new_map.values()))
            else:
                if self._closed:
                    raise RuntimeError('Shadow validator is closed.')
                self._desired_rules = dict(new_map)
                self._queue.append(_SyncJob(dict(new_map)))
                self._ensure_worker_locked()
                self._cond.notify_all()
        return promoted, seeded_histories

    def drain_predictions(self) -> tuple[Prediction, ...]:
        with self._cond:
            self._raise_if_error_locked()
            return self._ledger.drain_predictions()

    def pin_window(self, first_frame: int, last_frame: int) -> int:
        with self._cond:
            self._raise_if_error_locked()
            return self._ledger.pin_window(first_frame, last_frame)

    def expand_window_pin(self, token: int, last_frame: int) -> None:
        with self._cond:
            self._ledger.expand_window_pin(token, last_frame)

    def advance_window_pin(self, token: int, min_frame: int) -> None:
        with self._cond:
            self._ledger.advance_window_pin(token, min_frame)

    def release_window_pin(self, token: int) -> None:
        with self._cond:
            self._ledger.release_window_pin(token)

    def predictions_for_frame(self, frame: int, *, window_token: int | None = None) -> tuple[Prediction, ...]:
        with self._cond:
            self._raise_if_error_locked()
            return self._ledger.predictions_for_frame(frame, window_token=window_token)

    def advance_snapshot(
        self, window_token: int | None = None,
    ) -> tuple[int | None, int | None, dict[int, tuple[Prediction, ...]]]:
        """Return (earliest_incomplete, abandoned_from, hits_by_frame) under a single lock acquisition."""
        with self._cond:
            self._raise_if_error_locked()
            earliest = self._earliest_incomplete_locked()
            abandoned = self._abandoned_from
            if window_token is not None:
                pin = self._ledger.pinned_windows.get(window_token)
                if pin is not None:
                    return earliest, abandoned, dict(pin.hits_by_frame)
            return earliest, abandoned, dict(self._ledger.hits_by_frame)

    def wait_through(self, target_frame: int | None = None, *,
                     timeout: float | None = None, cancel=None) -> bool:
        deadline = None if timeout is None else monotonic() + max(0.0, timeout)
        with self._cond:
            self._raise_if_error_locked()
            if cancel is not None:
                raise_if_cancel_requested(cancel)
            while self._error is None:
                if self._is_abandoned_locked(target_frame):
                    return False
                done = (
                    (self._is_caught_up_locked() and not self._in_caught_up_hook)
                    if target_frame is None
                    else self._is_complete_through_locked(target_frame)
                )
                if done:
                    return True
                if self._closed and not self._processing and not self._in_caught_up_hook:
                    return False
                if cancel is not None:
                    raise_if_cancel_requested(cancel)
                wait_s = 0.05 if cancel is not None else None
                if deadline is not None:
                    remaining = deadline - monotonic()
                    if remaining <= 0:
                        return False
                    wait_s = remaining if wait_s is None else min(wait_s, remaining)
                self._cond.wait(wait_s)
            self._raise_if_error_locked()
            return False

    def merge_clip(self, clip: Clip, *, wait: bool = True, bounded: bool = False, cancel=None,
                   window_token: int | None = None) -> Clip:
        if not clip.samples:
            return clip
        first_frame = clip.samples[0].frame
        last_frame = clip.samples[-1].frame
        temp_pin_id: int | None = None
        temp_pin = None
        if wait:
            with self._cond:
                self._raise_if_error_locked()
                if cancel is not None:
                    raise_if_cancel_requested(cancel)
                existing_pin = self._ledger.clip_pin_for(clip)
                if existing_pin is None and window_token is None and not self._is_complete_through_locked(last_frame):
                    temp_pin_id, temp_pin = self._ledger.pin_manual(first_frame, last_frame)
        try:
            if wait:
                completed = self.wait_through(last_frame, cancel=cancel)
                if not completed:
                    raise RuntimeError('Shadow validation closed before completing requested clip.')
            with self._cond:
                self._raise_if_error_locked()
                handle: ClipEvidencePin | None = None
                if temp_pin is not None:
                    pin = temp_pin
                elif window_token is not None:
                    pin = self._ledger.pinned_windows.get(window_token)
                else:
                    pin = self._ledger.clip_pin_for(clip)
                incomplete = not self._is_complete_through_locked(last_frame)
                if not wait and incomplete and pin is None:
                    handle, pin = self._ledger.ensure_clip_pin(clip)
                elif isinstance(getattr(clip, '_shadow_pin', None), ClipEvidencePin):
                    handle = getattr(clip, '_shadow_pin')
                result = self._ledger.build_merged_clip(clip, pin=pin, bounded=bounded)
                if not wait and incomplete and handle is not None and result is not clip:
                    object.__setattr__(result, '_shadow_pin', handle)
                return result
        finally:
            if temp_pin_id is not None:
                with self._cond:
                    self._ledger.release_clip_pin(temp_pin_id)

    def trim(self, min_frame: int) -> None:
        with self._cond:
            self._ledger.trim(min_frame)
            if self._queue:
                self._queue, dropped = trim_expired_jobs(
                    self._queue, self._ledger.min_retained_frame, self._ledger.is_frame_pinned,
                )
                self._dropped_expired += dropped

    def close(self, *, wait: bool = False, cancel=None) -> None:
        if wait:
            self.wait_through(cancel=cancel)
        with self._cond:
            self._closed = True
            if not wait:
                dropped_frames = [item.seq for item in self._queue if isinstance(item, _FrameJob)]
                if dropped_frames:
                    earliest = min(dropped_frames)
                    self._abandoned_from = earliest if self._abandoned_from is None else min(self._abandoned_from, earliest)
                self._queue.clear()
            self._cond.notify_all()
            thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=2.0)

    def stats(self) -> dict:
        with self._cond:
            costs = list(self._costs)
            return dict(
                active_rules=list(self._desired_rules),
                queued=sum(1 for item in self._queue if isinstance(item, _FrameJob)),
                submitted_frame=self._submitted_frame,
                completed_frame=self._completed_frame,
                processed_frames=self._processed,
                dropped_expired=self._dropped_expired,
                pinned_clips=len(self._ledger.pinned_clips),
                predictions=len(self._ledger.predictions),
                closed=self._closed,
                abandoned_from=self._abandoned_from,
                eval_ms_p50_p95=[round(float(v), 2) for v in np.percentile(costs, [50, 95])] if costs else [],
                error=f'{type(self._error).__name__}: {self._error}' if self._error is not None else None,
            )

    def _record_worker_error(self, exc: BaseException) -> None:
        with self._cond:
            self._error = exc
            self._processing = False
            self._processing_frame = None
            self._in_caught_up_hook = False
            self._thread = None
            self._queue.clear()
            self._cond.notify_all()

    def _run_caught_up_hook(self) -> None:
        hook = self._on_caught_up
        if hook is None:
            return
        try:
            hook()
        finally:
            with self._cond:
                self._in_caught_up_hook = False
                self._cond.notify_all()

    def _run(self) -> None:
        while True:
            with self._cond:
                while not self._queue and not self._closed:
                    if not self._cond.wait(timeout=_IDLE_EXIT_S) and not self._queue:
                        self._thread = None
                        return
                if not self._queue:
                    self._thread = None
                    self._cond.notify_all()
                    return
                item = self._queue.popleft()
                self._processing = True
                if isinstance(item, _FrameJob):
                    self._processing_frame = item.seq
                    predictors = tuple(self._predictors.items())
                else:
                    self._processing_frame = None
                    current_predictors = dict(self._predictors)
            try:
                if isinstance(item, _SyncJob):
                    next_predictors = self._build_next_predictors(current_predictors, item.rules)
                    active_hues = active_transition_hues(item.rules.values())
                    with self._cond:
                        self._predictors = next_predictors
                        self._sequences.prune(active_hues)
                        self._processing = False
                        run_hook = (
                            self._on_caught_up is not None
                            and not self._closed
                            and self._is_caught_up_locked()
                        )
                        if run_hook:
                            self._in_caught_up_hook = True
                        self._cond.notify_all()
                    if run_hook:
                        self._run_caught_up_hook()
                    continue
                started = perf_counter()
                if self._last_segment != item.segment:
                    self._sequences.reset()
                    for _, predictor in predictors:
                        predictor.reset()
                    self._last_segment = item.segment
                view = (
                    build_shared_frame_view(item.pixels, item.ms, item.motion, predictors, self._sequences)
                    if item.pixels is not None and predictors else None
                )
                hits: list[Prediction] = []
                covered = tuple(num for num, _ in predictors)
                for _, predictor in predictors:
                    _, hit = predictor.observe(item.seq, item.ms, item.pixels, item.motion, item.loss, view=view)
                    if hit is not None:
                        hits.append(hit)
                elapsed_ms = (perf_counter() - started) * 1000.0
                with self._cond:
                    self._ledger.record(item.seq, covered, tuple(hits))
                    self._completed_frame = item.seq
                    self._processed += 1
                    self._costs.append(elapsed_ms)
                    self._processing = False
                    self._processing_frame = None
                    run_hook = (
                        self._on_caught_up is not None
                        and not self._closed
                        and self._is_caught_up_locked()
                    )
                    if run_hook:
                        self._in_caught_up_hook = True
                    self._cond.notify_all()
                if run_hook:
                    self._run_caught_up_hook()
            except BaseException as exc:
                self._record_worker_error(exc)
                return
