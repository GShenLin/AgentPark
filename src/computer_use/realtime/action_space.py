"""Action space, timed combat chunks, local reflex policies, and tracker configuration."""
from __future__ import annotations

from typing import Literal

from pydantic import Field, model_validator

from .policy import Contract

LIVE_MOVEMENT_KEYS = ('w', 'a', 's', 'd', 'space', 'shift', 'ctrl')
LIVE_COMBAT_KEYS = (
    'q', 'e', 'r', 'f', 'g', 't',
    'z', 'x', 'c', 'v', 'b', 'i', 'u', 'j', 'm',
    'tab', 'escape',
    '1', '2', '3', '4', '5', '6', '7', '8',
)
LIVE_MOUSE_BUTTONS = ('mouse_left', 'mouse_right', 'mouse_middle')
LIVE_ALL_KEYS = (*LIVE_MOVEMENT_KEYS, *LIVE_COMBAT_KEYS)
LIVE_DISPATCH_CONTROLS = (*LIVE_ALL_KEYS, *LIVE_MOUSE_BUTTONS)
LIVE_ALL_CONTROLS = (*LIVE_ALL_KEYS, 'move_relative', *LIVE_MOUSE_BUTTONS)

LiveKey = Literal[
    'w', 'a', 's', 'd', 'space', 'shift', 'ctrl',
    'q', 'e', 'r', 'f', 'g', 't',
    'z', 'x', 'c', 'v', 'b', 'i', 'u', 'j', 'm',
    'tab', 'escape',
    '1', '2', '3', '4', '5', '6', '7', '8',
]
LiveMouseButton = Literal['mouse_left', 'mouse_right', 'mouse_middle']
LiveDispatchControl = Literal[
    'w', 'a', 's', 'd', 'space', 'shift', 'ctrl',
    'q', 'e', 'r', 'f', 'g', 't',
    'z', 'x', 'c', 'v', 'b', 'i', 'u', 'j', 'm',
    'tab', 'escape',
    '1', '2', '3', '4', '5', '6', '7', '8',
    'mouse_left', 'mouse_right', 'mouse_middle',
]
LiveControl = Literal[
    'w', 'a', 's', 'd', 'space', 'shift', 'ctrl',
    'q', 'e', 'r', 'f', 'g', 't',
    'z', 'x', 'c', 'v', 'b', 'i', 'u', 'j', 'm',
    'tab', 'escape',
    '1', '2', '3', '4', '5', '6', '7', '8',
    'move_relative', 'mouse_left', 'mouse_right', 'mouse_middle',
]


class ChunkAction(Contract):
    """One timed press-and-release inside a local 125Hz combat action chunk."""

    control: LiveDispatchControl
    at_ms: int = Field(default=0, ge=0, le=5000)
    duration_ms: int = Field(default=90, ge=30, le=3000)

    @property
    def end_ms(self) -> int:
        return self.at_ms + self.duration_ms


class ActionChunk(Contract):
    """Short timed combat/movement sequence executed continuously by the local cerebellum.

    Supports simultaneous inputs (e.g. hold mouse_right guard while pressing mouse_left,
    or shift+a side-dodge) and chained combos (light-light-heavy-dodge cancel).
    """

    steps: list[ChunkAction] = Field(min_length=1, max_length=16)
    repeat: bool = False
    interval_ms: int = Field(default=0, ge=0, le=5000)
    preempt_movement: bool = False

    @model_validator(mode='after')
    def validate_timeline(self):
        # Disallow overlapping holds of the exact same control or opposite WASD directions.
        intervals: dict[str, list[tuple[int, int]]] = {}
        for step in self.steps:
            bucket = intervals.setdefault(step.control, [])
            for start, end in bucket:
                if step.at_ms < end and start < step.end_ms:
                    raise ValueError(f'Overlapping chunk steps for control {step.control!r}.')
            bucket.append((step.at_ms, step.end_ms))
        for left, right in (('w', 's'), ('a', 'd')):
            for s1, e1 in intervals.get(left, ()):
                for s2, e2 in intervals.get(right, ()):
                    if s1 < e2 and s2 < e1:
                        raise ValueError(f'Conflicting movement directions {left!r} and {right!r} overlap in chunk.')
        return self

    @property
    def duration_ms(self) -> int:
        return max(step.end_ms for step in self.steps)

    @property
    def cycle_ms(self) -> int:
        return max(self.duration_ms + 30, self.interval_ms)

    def controls_used(self) -> set[str]:
        return {step.control for step in self.steps}


class CombatReflex(Contract):
    """Local sub-15ms defensive reflexes executed without waiting for cloud System 2."""

    on_hit: Literal['release', 'continue', 'chunk'] = 'release'
    hit_chunk: ActionChunk | None = None
    hit_cooldown_ms: int = Field(default=600, ge=150, le=5000)
    on_threat_flash: ActionChunk | None = None
    threat_cooldown_ms: int = Field(default=650, ge=150, le=5000)
    threat_threshold: float = Field(default=0.14, ge=0.04, le=0.60)

    @model_validator(mode='after')
    def validate_reflex(self):
        if self.on_hit == 'chunk' and self.hit_chunk is None:
            raise ValueError('on_hit="chunk" requires hit_chunk.')
        if self.on_hit != 'chunk' and self.hit_chunk is not None:
            raise ValueError('hit_chunk is only valid when on_hit="chunk".')
        if self.hit_chunk and self.hit_chunk.repeat:
            raise ValueError('hit_chunk must be a one-shot reflex, not repeating.')
        if self.on_threat_flash and self.on_threat_flash.repeat:
            raise ValueError('on_threat_flash must be a one-shot reflex, not repeating.')
        return self

    def controls_used(self) -> set[str]:
        used: set[str] = set()
        if self.hit_chunk:
            used.update(self.hit_chunk.controls_used())
        if self.on_threat_flash:
            used.update(self.on_threat_flash.controls_used())
        return used


class TrackerConfig(Contract):
    """Local System-1 visual tracker and 2D camera-servo configuration."""

    backend: Literal['auto', 'vittrack', 'correlation'] = 'auto'
    coast_ms: int = Field(default=400, ge=0, le=1500)
    pitch_enabled: bool = True
    auto_calibrate: bool = True
    stuck_detection: bool = True
    threat_detection: bool = False
    temporal_frames: int = Field(default=3, ge=1, le=4)
