"""Timed relative camera turns on the same clock as an actor's button sequence."""
from __future__ import annotations

from pydantic import Field, model_validator

from .policy import Contract


class PanStep(Contract):
    at_ms: int = Field(ge=0, description='Start time relative to the entire drive.')
    yaw: int = Field(default=0, ge=-4000, le=4000)
    pitch: int = Field(default=0, ge=-4000, le=4000)
    pan_ms: int = Field(default=450, ge=40, le=3000)

    @model_validator(mode='after')
    def nonzero(self):
        if not (self.yaw or self.pitch):
            raise ValueError('Each turn requires yaw or pitch.')
        return self

    @property
    def end_ms(self) -> int:
        return self.at_ms + self.pan_ms


def validate_turns(yaw: int, pitch: int, duration: int, turns: list[PanStep]) -> None:
    """Validate non-overlapping segments once, in actor-specified order."""
    end = duration if yaw or pitch else 0
    for turn in turns:
        if turn.at_ms < end:
            raise ValueError('Turns must be in time order without overlap, including the first pan.')
        end = turn.end_ms


def sample_path(drive, elapsed: float) -> tuple[int, int, int, int, int, bool]:
    """Absolute targets plus per-axis speed bounds and the current horizontal direction."""
    elapsed = max(0., elapsed)
    t = min(elapsed, drive.pan_ms/1000)
    dx, dy = round(drive.yaw*t), round(drive.pitch*t)
    speed_x, speed_y = abs(drive.yaw), abs(drive.pitch)
    yaw = drive.yaw
    active = bool(drive.yaw or drive.pitch) and elapsed < drive.pan_ms/1000
    for turn in drive.turns:
        if elapsed < turn.at_ms/1000:
            break
        active = elapsed < turn.end_ms/1000
        t = elapsed - turn.at_ms/1000 if active else turn.pan_ms/1000
        dx += round(turn.yaw*t)
        dy += round(turn.pitch*t)
        yaw = turn.yaw
        if turn.yaw:
            speed_x = abs(turn.yaw)
        if turn.pitch:
            speed_y = abs(turn.pitch)
    return dx, dy, speed_x, speed_y, yaw, active
