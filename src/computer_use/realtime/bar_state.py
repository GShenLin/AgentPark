"""Independent evidence of depletion per HUD bar, on the perception thread."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from pydantic import Field

from .action_space import LiveDispatchControl
from .policy import Contract


class Depletion(Contract):
    resume_at: float = Field(gt=0, le=1, description=(
        'Confirmed refill fraction ending this test. Choose from observed recovery, not the first rise.'))
    avoid: list[LiveDispatchControl] = Field(min_length=1, description=(
        'Actor-selected ineffective controls to withhold during visible depletion and refill only.'))


@dataclass(frozen=True)
class BarReading:
    index: int
    region: tuple[int, int, int, int]
    level: float | None
    state: Literal['unknown', 'low', 'above', 'empty', 'refilling']
    unavailable: tuple[str, ...] = ()


class BarTrack:
    """A visible, independent marker distinguishes missing fill from missing HUD."""

    def __init__(self):
        self.state = 'unknown'
        self.pending = None
        self.count = 0
        self.depleted = False

    def observe(self, index, cue, level):
        box = cue.region
        region = (box.x, box.y, box.width, box.height)
        if level is None or (level == 0 and not cue.anchored):
            self.pending = None
            self.count = 0
            self.state = 'unknown'
            self.depleted = False
            return BarReading(index, region, None, self.state)
        release = cue.depletion.resume_at if cue.depletion else cue.below
        if level == 0:
            phase = 'empty'
        elif self.depleted and level < release:
            phase = 'refilling'
        else:
            phase = 'low' if level < cue.below else 'above'
        self.count = self.count+1 if self.pending == phase else 1
        self.pending = phase
        if self.count >= cue.confirmations:
            self.state = phase
            self.depleted = phase in ('empty', 'refilling')
        withheld = tuple(cue.depletion.avoid) if self.depleted and cue.depletion else ()
        return BarReading(index, region, round(level, 4), self.state, withheld)
