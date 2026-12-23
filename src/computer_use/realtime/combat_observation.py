"""Generic, anchor-verified combat observation validity tracker.

Detects sustained loss of an active, independently anchored combat resource
measurement without inferring victory, defeat, or any game-specific state.
"""
from __future__ import annotations

from dataclasses import dataclass

from .resource_signal import DROP_WINDOW_MS

CONTINUOUS_GAP_MS = 180
# Minimum single-segment independent-anchor stability: >= 3 consecutive continuous
# readings spanning >= 100ms (matches GaugeTrigger.stable_ms minimum bound and
# meter calibration's >= 3 readings, rejecting 1-2 frame flickers and sub-100ms bursts).
VISIBLE_CONFIRM_MS = 100
VISIBLE_CONFIRM_FRAMES = 3
# Sustained un-obscured marker absence: reuses ResourceHistory's DROP_WINDOW_MS (450ms,
# well above 220ms transient occlusion and 240ms zero-fade grace) with >= 4 continuous
# absent samples (ceil(450/180) + 1), never bridging across >180ms segment breaks.
LOSS_CONFIRM_MS = DROP_WINDOW_MS
LOSS_CONFIRM_FRAMES = 4
RECOVER_CONFIRM_FRAMES = 2


@dataclass(frozen=True)
class ObservationLoss:
    """Verified loss of a previously sustained combat resource observation."""

    frame: int
    ms: int
    absent_since_frame: int
    absent_since_ms: int
    duration_ms: int
    last_visible_frame: int
    last_visible_ms: int
    last_visible_level: float


def explicit_combat_intent(
    drive=None,
    *,
    decision=None,
    measuring: bool = False,
) -> bool:
    """Return True only when a drive or decision declares verifiable combat or defensive intent.

    Attached action chunks (directional or non-directional, with travel=True or travel=False)
    execute normally under DriveScheduler, but never confer combat or predictive-guard
    authorization on their own without an explicit combat/defensive declaration or active
    measurement.
    """
    if measuring:
        return True
    if drive is None and decision is not None:
        drive = getattr(decision, 'drive', None)
    if decision is not None:
        if (
            getattr(decision, 'guard', None) is not None
            or getattr(decision, 'on_loss', None) is not None
            or getattr(decision, 'intercept', None) is not None
            or bool(getattr(decision, 'reuse_intercept', False))
            or getattr(decision, 'trial', None) is not None
            or bool(getattr(decision, 'arm_now', None))
            or bool(getattr(decision, 'reuse_cues', False))
            or bool(getattr(decision, 'keep_trigger', False))
            or bool(getattr(decision, 'move_counters', None))
            or bool(getattr(decision, 'adopt_counters', None))
            or getattr(decision, 'kind', None) == 'recall'
        ):
            return True
    if drive is None:
        return False
    return bool(
        drive.button is not None
        or drive.on_gauge is not None
        or drive.on_no_depletion is not None
        or bool(drive.cues)
    )


class CombatObservationTracker:
    """Track sustained loss of an independently anchored resource during active combat.

    Invariants:
    - Never infers defeat/victory from a bar value or its disappearance.
    - A visible 0.0 reading is a valid observation, never observation loss.
    - Transient VFX occlusion (obscured=True) proves the independent HUD anchor is
      still visible and resets any absence accumulation.
    - Non-combat dynamic HUD auto-hide never triggers invalidation.
    - Capture discontinuities / focus pauses never bridge across gaps to manufacture a loss.
    - Latches once per disappearance episode until visibility recovers or a fresh
      post-loss combat policy explicitly resumes.
    """

    def __init__(
        self,
        *,
        continuous_gap_ms: int = CONTINUOUS_GAP_MS,
        visible_confirm_ms: int = VISIBLE_CONFIRM_MS,
        visible_confirm_frames: int = VISIBLE_CONFIRM_FRAMES,
        loss_confirm_ms: int = LOSS_CONFIRM_MS,
        loss_confirm_frames: int = LOSS_CONFIRM_FRAMES,
        recover_confirm_frames: int = RECOVER_CONFIRM_FRAMES,
    ) -> None:
        self.continuous_gap_ms = continuous_gap_ms
        self.visible_confirm_ms = visible_confirm_ms
        self.visible_confirm_frames = visible_confirm_frames
        self.loss_confirm_ms = loss_confirm_ms
        self.loss_confirm_frames = loss_confirm_frames
        self.recover_confirm_frames = recover_confirm_frames

        self._segment: int | None = None
        self._last_ms: int | None = None
        self._visible_since_ms: int | None = None
        self._visible_frames = 0
        self._combat_seen_while_visible = False
        self._combat_active_at_last_visible = False
        self._last_visible_frame: int | None = None
        self._last_visible_ms: int | None = None
        self._last_visible_level: float | None = None

        self._absent_since_frame: int | None = None
        self._absent_since_ms: int | None = None
        self._absent_frames = 0
        self._lost = False
        self._recover_frames = 0

    @property
    def is_lost(self) -> bool:
        return self._lost

    def _is_armed_visible(self) -> bool:
        return (
            self._visible_since_ms is not None
            and self._last_visible_ms is not None
            and self._last_visible_frame is not None
            and self._last_visible_level is not None
            and self._visible_frames >= self.visible_confirm_frames
            and (self._last_visible_ms - self._visible_since_ms) >= self.visible_confirm_ms
        )

    def has_combat_observation(self, segment: int | None = None) -> bool:
        """True when this segment has an established active combat anchor (surviving brief transient misses)."""
        if self._lost:
            return False
        if segment is not None and self._segment != segment:
            return False
        return bool(
            self._is_armed_visible()
            and self._combat_seen_while_visible
            and self._combat_active_at_last_visible
        )

    def _clear_visibility(self) -> None:
        self._visible_since_ms = None
        self._visible_frames = 0
        self._combat_seen_while_visible = False
        self._combat_active_at_last_visible = False

    def _clear_absence(self) -> None:
        self._absent_since_frame = None
        self._absent_since_ms = None
        self._absent_frames = 0

    def on_discontinuity(self) -> None:
        """Break continuity across capture gaps, focus pauses, or segment boundaries."""
        self._last_ms = None
        self._clear_visibility()
        self._clear_absence()
        self._recover_frames = 0

    def note_fresh_combat_policy(self) -> None:
        """Allow an explicit post-loss combat policy (decided on a fresh frame) to run."""
        if self._lost:
            self._lost = False
            self._recover_frames = 0
            self._clear_absence()

    def observe(
        self,
        frame: int,
        ms: int,
        segment: int,
        level: float | None,
        *,
        obscured: bool = False,
        combat_context: bool = False,
    ) -> ObservationLoss | None:
        if obscured and level is not None:
            raise ValueError('An obscured reading cannot report a fill level.')

        continuous = (
            self._segment == segment
            and self._last_ms is not None
            and 0 < ms - self._last_ms <= self.continuous_gap_ms
        )
        if not continuous and self._last_ms is not None:
            self.on_discontinuity()
        self._segment = segment
        self._last_ms = ms

        # Visible reading (including 0.0) confirms the independent HUD anchor is present.
        if level is not None:
            self._clear_absence()
            if self._lost:
                self._recover_frames += 1
                if self._recover_frames >= self.recover_confirm_frames:
                    self._lost = False
                    self._recover_frames = 0
            if self._visible_since_ms is None:
                self._visible_since_ms = ms
                self._visible_frames = 1
                self._combat_seen_while_visible = bool(combat_context)
            else:
                self._visible_frames += 1
                self._combat_seen_while_visible = self._combat_seen_while_visible or bool(combat_context)
            self._combat_active_at_last_visible = bool(combat_context)
            self._last_visible_frame = frame
            self._last_visible_ms = ms
            self._last_visible_level = float(level)
            return None

        # Transient VFX occlusion: independent marker is still visible; do not accumulate loss.
        if obscured:
            self._clear_absence()
            self._recover_frames = 0
            if combat_context:
                self._combat_seen_while_visible = True
                self._combat_active_at_last_visible = True
            return None

        # Independent HUD anchor is absent (level is None and not obscured).
        self._recover_frames = 0
        if self._lost:
            return None

        armed_visible = self._is_armed_visible()
        # Require an established combat anchor in this continuous visible run AND
        # active combat/observation-dependent context throughout the absence:
        # exiting to independent traversal clears pending absence, while an explicit
        # combat policy decided on the last visible frame after a brief traversal
        # (with the same combat-established anchor continuously visible) still
        # confirms observation loss cleanly.
        combat_qualified = (
            armed_visible
            and self._combat_seen_while_visible
            and combat_context
        )
        if not combat_qualified:
            self._clear_visibility()
            self._clear_absence()
            return None

        if self._absent_since_ms is None:
            self._absent_since_frame = frame
            self._absent_since_ms = ms
            self._absent_frames = 1
        else:
            self._absent_frames += 1

        duration = ms - self._absent_since_ms
        if self._absent_frames >= self.loss_confirm_frames and duration >= self.loss_confirm_ms:
            event = ObservationLoss(
                frame=frame,
                ms=ms,
                absent_since_frame=self._absent_since_frame,
                absent_since_ms=self._absent_since_ms,
                duration_ms=duration,
                last_visible_frame=self._last_visible_frame,
                last_visible_ms=self._last_visible_ms,
                last_visible_level=self._last_visible_level,
            )
            self._lost = True
            self._clear_visibility()
            self._clear_absence()
            return event
        return None
