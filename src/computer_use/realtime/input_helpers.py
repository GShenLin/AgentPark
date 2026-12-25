"""Internal helpers for InputDriver: scheduled holds, sub-pixel camera smoothing, and telemetry."""
from __future__ import annotations

from dataclasses import dataclass

from ..contracts import ControlBusy
from .contracts import InputSummary, ReflexDevice


@dataclass
class ScheduledHold:
    control: str
    start_at: float
    end_at: float
    pressed: bool = False
    done: bool = False


class CameraSmoother:
    """Distributes relative mouse camera deltas smoothly across camera_ms with sub-pixel carry."""

    def __init__(self) -> None:
        self.rem_dx: float = 0.0
        self.rem_dy: float = 0.0
        self.end_at: float = 0.0
        self.last_at: float = 0.0
        self.acc_x: float = 0.0
        self.acc_y: float = 0.0

    @property
    def active(self) -> bool:
        return bool(self.rem_dx or self.rem_dy)

    def configure(self, dx: int, dy: int, duration_ms: int, now: float) -> None:
        self.rem_dx = float(dx)
        self.rem_dy = float(dy)
        self.acc_x = 0.0
        self.acc_y = 0.0
        self.last_at = now
        self.end_at = now + (duration_ms / 1000.0) if (dx or dy) else now

    def reset(self) -> None:
        self.rem_dx = 0.0
        self.rem_dy = 0.0
        self.acc_x = 0.0
        self.acc_y = 0.0

    def tick(self, device: ReflexDevice, now: float) -> tuple[int, int, bool]:
        """Advance camera pan; returns (sent_dx, sent_dy, yielded_to_player)."""
        dt = max(0.0, now - self.last_at)
        self.last_at = now
        remaining = self.end_at - now
        if remaining <= 0.0:
            step_x = int(round(self.rem_dx + self.acc_x))
            step_y = int(round(self.rem_dy + self.acc_y))
            self.reset()
        else:
            frac = min(1.0, dt / max(dt, remaining))
            dx_f = self.rem_dx * frac + self.acc_x
            dy_f = self.rem_dy * frac + self.acc_y
            step_x = int(round(dx_f))
            step_y = int(round(dy_f))
            self.acc_x = dx_f - step_x
            self.acc_y = dy_f - step_y
            self.rem_dx -= dx_f - self.acc_x
            self.rem_dy -= dy_f - self.acc_y
        if not (step_x or step_y):
            return 0, 0, False
        try:
            device.relative(step_x, step_y)
            return step_x, step_y, False
        except ControlBusy:
            return 0, 0, True


class DriverTelemetry:
    """Accumulates per-review input and reflex telemetry for InputSummary."""

    def __init__(self, now: float) -> None:
        self.since = now
        self.dispatched: list[str] = []
        self.cam_x = 0
        self.cam_y = 0
        self.reflex_triggers = 0
        self.reflex_log: list[str] = []
        self.mode_switches: list[str] = []
        self.player_yielded: list[str] = []
        self.focus_waits = 0

    def harvest(self, now: float, held_move: set[str], active_mode: str) -> InputSummary:
        summary = InputSummary(
            elapsed_ms=round((now - self.since) * 1000),
            held_move=tuple(sorted(held_move)),
            dispatched=list(self.dispatched),
            camera_dx_sent=self.cam_x,
            camera_dy_sent=self.cam_y,
            reflex_triggers=self.reflex_triggers,
            reflex_log=list(self.reflex_log),
            active_mode=active_mode,
            mode_switches=list(self.mode_switches),
            player_yielded=list(self.player_yielded),
            focus_waits=self.focus_waits,
        )
        self.since = now
        self.dispatched.clear()
        self.cam_x = 0
        self.cam_y = 0
        self.reflex_triggers = 0
        self.reflex_log.clear()
        self.mode_switches.clear()
        self.player_yielded.clear()
        self.focus_waits = 0
        return summary
