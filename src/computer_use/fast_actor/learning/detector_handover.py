"""Atomic frame-boundary rule/clock handover and live/shadow prediction coordination."""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from threading import Lock
from typing import Any, Iterable, Literal

from ...realtime.anticipation import Prediction, Predictor, Rule
from ...realtime.temporal_pattern import SequenceBank
from ...realtime.visual_pattern import ObjectSignal
from .shadow_ledger import active_transition_hues, build_shared_frame_view, sort_dedupe_predictions
from .shadow_validation import ShadowValidator


@dataclass(frozen=True)
class FrameSnapshot:
    """Single consistent clock, live predictor set, shadow state, and segment for one frame."""
    clock: Any
    live_predictors: tuple[tuple[int, Predictor], ...]
    live_sequences: SequenceBank
    shadow_active: bool
    segment: int


class DetectorHandover:
    """Own monotonic rule/clock installation across live perception and off-path shadow validation.

    Lock ordering invariant: always acquire ``self._lock`` before ``self.shadow._cond``,
    and never block waiting on shadow completion while holding ``self._lock``.
    """

    def __init__(self, episode, rules: Iterable[Rule], eligible: frozenset[int]):
        all_rules = tuple(rules)
        self._episode = episode
        self._lock = Lock()
        self._in_flight_samples = 0
        self._pending_install: tuple[Any, int] | None = None
        self.predictors: dict[int, Predictor] = {
            rule.number: Predictor(rule) for rule in all_rules if rule.number in eligible
        }
        self.live_sequences = SequenceBank()
        self.shadow = ShadowValidator(
            (rule for rule in all_rules if rule.number not in eligible),
            on_caught_up=self.commit_pending,
        )
        self.live_predictions: deque[Prediction] = deque()
        self.summary_predictions: deque[Prediction] = deque(maxlen=256)

    @property
    def pending_install(self) -> tuple[Any, int] | None:
        with self._lock:
            return self._pending_install

    def begin_frame(self) -> FrameSnapshot:
        with self._lock:
            self._commit_pending_install_locked()
            snapshot = FrameSnapshot(
                clock=self._episode.clock,
                live_predictors=tuple(self.predictors.items()),
                live_sequences=self.live_sequences,
                shadow_active=self.shadow.active,
                segment=self._episode.segment,
            )
            self._in_flight_samples += 1
            return snapshot

    def end_frame(self) -> None:
        with self._lock:
            self._in_flight_samples -= 1
            if self._in_flight_samples == 0:
                self._commit_pending_install_locked()

    def on_discontinuity(self) -> None:
        with self._lock:
            self._episode.segment += 1
            self.live_sequences.reset()
            for predictor in self.predictors.values():
                predictor.reset()

    @staticmethod
    def evaluate_live(
        snapshot: FrameSnapshot, seq: int, ms: int, frame, motion, loss,
    ) -> tuple[dict[int, ObjectSignal], list[Prediction]]:
        objects: dict[int, ObjectSignal] = {}
        hits: list[Prediction] = []
        live_predictors = snapshot.live_predictors
        if not live_predictors:
            return objects, hits
        view = build_shared_frame_view(frame, ms, motion, live_predictors, snapshot.live_sequences)
        for number, predictor in live_predictors:
            obj, hit = predictor.observe(seq, ms, frame, motion, loss, view=view)
            objects[number] = obj
            if hit:
                hits.append(hit)
        return objects, hits

    def record_summary(self, hits: tuple[Prediction, ...] | list[Prediction]) -> None:
        if not hits:
            return
        merged = sort_dedupe_predictions((*self.summary_predictions, *hits))
        self.summary_predictions.clear()
        self.summary_predictions.extend(merged[-self.summary_predictions.maxlen:])

    def record_live_hits(self, hits: list[Prediction]) -> None:
        if not hits:
            return
        self.live_predictions.extend(hits)
        self.record_summary(hits)

    def trim_live(self, min_frame: int) -> None:
        while self.live_predictions and self.live_predictions[0].frame < min_frame:
            self.live_predictions.popleft()

    def drain_shadow_predictions(self) -> tuple[Prediction, ...]:
        hits = self.shadow.drain_predictions()
        if hits:
            self.record_summary(hits)
        return hits

    def clip_live_predictions(self, first_ms: int, last_ms: int, last_frame: int, *, bounded: bool) -> tuple[Prediction, ...]:
        return sort_dedupe_predictions(
            p for p in self.live_predictions
            if ((first_ms <= p.at_ms <= last_ms and p.frame <= last_frame) if bounded else (p.at_ms >= first_ms))
        )

    def _revoke_ineligible_locked(self, eligible: frozenset[int]) -> None:
        short = self._episode.short
        revoked = set(short.eligible) - set(eligible)
        if not revoked:
            return
        short.eligible = frozenset(r for r in short.eligible if r not in revoked)
        if short.trial and short.trial.rule not in short.eligible:
            short.trial = None
            if short.pending and short.pending.rule is not None:
                short.pending = None

    def _can_install_locked(self, detectors) -> bool:
        if self._in_flight_samples > 0:
            return False
        promoting = detectors.eligible & set(self.shadow.rule_ids)
        if promoting and not self.shadow.is_caught_up():
            return False
        return True

    def _apply_install_locked(self, detectors, through: int) -> None:
        episode = self._episode
        if through <= episode.learned_through:
            raise ValueError('Out-of-order incident result.')
        eligible = detectors.eligible
        shadow_rules = [r for r in detectors.rules if r.number not in eligible]
        shadow_ids = set(self.shadow.rule_ids)
        # Construct all new live predictors and sync shadow BEFORE mutating episode state so failures are atomic.
        fresh_live = {
            r.number: Predictor(r)
            for r in detectors.rules
            if r.number in eligible and r.number not in self.predictors and r.number not in shadow_ids
        }
        promoted, seeded_histories = self.shadow.sync_rules(
            shadow_rules, promote_ids=eligible, current_segment=episode.segment,
        )
        # Build next live map before mutating episode state.
        next_predictors: dict[int, Predictor] = {}
        for r in detectors.rules:
            if r.number not in eligible:
                continue
            if r.number in self.predictors:
                next_predictors[r.number] = self.predictors[r.number]
            elif r.number in promoted:
                next_predictors[r.number] = promoted[r.number]
            elif r.number in fresh_live:
                next_predictors[r.number] = fresh_live[r.number]
            else:
                next_predictors[r.number] = Predictor(r)
        if self._pending_install is not None and self._pending_install[1] <= through:
            self._pending_install = None
        episode.learned_through = through
        for hue, hist in seeded_histories.items():
            self.live_sequences.seed_history(hue, hist)
        self.predictors = next_predictors
        self.live_sequences.prune(active_transition_hues(r for r in detectors.rules if r.number in eligible))
        episode.short.eligible = eligible
        episode.previous_phase_frames += episode.clock.phases.frames
        episode.phase_log.extend(episode.clock.phases.seen)
        episode.retrieval.refresh(detectors.motor.moves)
        episode.clock.refuted_impacts = frozenset(detectors.motor.refuted_impacts)
        if episode.short.trial and episode.short.trial.rule not in episode.short.eligible:
            episode.short.trial = None
            if episode.short.pending and episode.short.pending.rule is not None:
                episode.short.pending = None

    def _commit_pending_install_locked(self) -> bool:
        if self._pending_install is None:
            return False
        detectors, through = self._pending_install
        if through <= self._episode.learned_through:
            self._pending_install = None
            return False
        if not self._can_install_locked(detectors):
            return False
        self._apply_install_locked(detectors, through)
        return True

    def commit_pending(self) -> bool:
        with self._lock:
            return self._commit_pending_install_locked()

    def try_install(self, detectors, through: int) -> bool:
        """Atomically install at a clean boundary, or stage monotonic handover for the next clean boundary."""
        with self._lock:
            effective = max(self._episode.learned_through, self._pending_install[1] if self._pending_install else -1)
            if through <= effective:
                raise ValueError('Out-of-order incident result.')
            if self._can_install_locked(detectors):
                self._apply_install_locked(detectors, through)
                return True
            self._revoke_ineligible_locked(detectors.eligible)
            self._pending_install = (detectors, through)
            return False

    def poll_staged_install(self, detectors, through: int) -> Literal['committed', 'pending', 'superseded']:
        """Check whether a previously staged handover committed at a clean gap, is still pending, or was superseded."""
        with self._lock:
            if self._episode.learned_through == through:
                return 'committed'
            if self._episode.learned_through > through:
                return 'superseded'
            if self._pending_install is not None:
                pending_detectors, pending_through = self._pending_install
                if pending_through > through:
                    return 'superseded'
                if pending_through == through:
                    if self._can_install_locked(pending_detectors):
                        self._apply_install_locked(pending_detectors, pending_through)
                        return 'committed'
                    return 'pending'
            if self._can_install_locked(detectors):
                self._apply_install_locked(detectors, through)
                return 'committed'
            self._revoke_ineligible_locked(detectors.eligible)
            self._pending_install = (detectors, through)
            return 'pending'

    def install(self, detectors, through: int) -> None:
        self.try_install(detectors, through)
