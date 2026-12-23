"""Resolve guard readiness for one capture, before or after writer activation."""
from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from ...realtime.combat_observation import CombatObservationTracker
from ...realtime.drive_contracts import Drive, DriveMatch

if TYPE_CHECKING:
    from ...realtime.drive import DriveScheduler
    from ...realtime.short_horizon import ShortHorizon


def is_unconfirmed_traversal_standby(
    drive: Drive | None,
    *,
    resource_configured: bool,
    resource_visible: bool,
    combat_observation_established: bool,
    measuring: bool,
    measured_guard: bool,
    loss_detected: bool,
) -> bool:
    """True when a metered open-traversal drive has only pre-armed standby guard without combat confirmation."""
    if not resource_configured or drive is None or not drive.travel:
        return False
    if (
        drive.button is not None
        or bool(drive.cues)
        or drive.on_no_depletion is not None
        or drive.view == 'track'
    ):
        return False
    return not (
        resource_visible
        or combat_observation_established
        or measuring
        or measured_guard
        or loss_detected
    )


@dataclass(frozen=True, slots=True)
class GuardObservation:
    drive: Drive | None
    pending: bool
    gauge_active: bool
    measured_guard: bool

    @classmethod
    def capture(cls, writer: DriveScheduler, short: ShortHorizon, match: DriveMatch) -> GuardObservation:
        """Under the engine condition, mirror DriveReactions.arm and observe_loss."""
        generation = match.generation
        active = writer.generation == generation
        pending = not active and writer.pending is not None and writer.pending[0] == generation
        drive = writer.pending[1] if pending else writer.drive if active else None
        reactions = writer.reactions
        lost = match.gauge is not None and match.gauge.lost
        # A new trigger resets the previous measurement unless its release is still armed.
        # The published guard may still bear the measured flag from the prior review.
        fresh_trigger = drive is not None and drive.on_gauge is not None and not reactions.release_armed
        reset = lost or (pending and fresh_trigger)
        gauge_active = (pending or active) and not reset and reactions.gauge_fired
        measured = (generation == short.generation and short.measured_guard and not reset
                    and not (fresh_trigger and not gauge_active))
        return cls(drive, pending, gauge_active, measured)

    def standby(self, tracker: CombatObservationTracker | None, segment: int, *,
                visible: bool, loss_detected: bool) -> bool:
        return is_unconfirmed_traversal_standby(
            self.drive, resource_configured=tracker is not None, resource_visible=visible,
            combat_observation_established=tracker is not None and tracker.has_combat_observation(segment),
            measuring=self.gauge_active, measured_guard=self.measured_guard, loss_detected=loss_detected,
        )
