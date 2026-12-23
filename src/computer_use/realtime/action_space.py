"""Action space, timed combat chunks, local reflex policies, and tracker configuration."""
from __future__ import annotations

from typing import Literal, get_args

from pydantic import Field, model_validator

from .directions import validation_directions
from .policy import Contract

MovementKey = Literal['w', 'a', 's', 'd', 'space', 'shift', 'ctrl']
CombatKey = Literal[
    'q', 'e', 'r', 'f', 'g', 't',
    'z', 'x', 'c', 'v', 'b', 'i', 'u', 'j', 'm',
    '1', '2', '3', '4', '5', '6', '7', '8',
]
MenuKey = Literal['tab', 'escape', 'enter', 'up', 'down', 'left', 'right']
LiveKey = Literal[MovementKey, CombatKey, MenuKey, 'h', 'k', 'l', 'n', 'o', 'p', 'y', '0', '9']
LiveMouseButton = Literal['mouse_left', 'mouse_right', 'mouse_middle']
LiveDispatchControl = Literal[LiveKey, LiveMouseButton]
LiveControl = Literal[LiveKey, 'move_relative', LiveMouseButton]

LIVE_MOVEMENT_KEYS = get_args(MovementKey)
LIVE_COMBAT_KEYS = get_args(CombatKey)
LIVE_MOUSE_BUTTONS = get_args(LiveMouseButton)
LIVE_ALL_KEYS = get_args(LiveKey)
LIVE_DISPATCH_CONTROLS = get_args(LiveDispatchControl)
LIVE_ALL_CONTROLS = get_args(LiveControl)


class ChunkAction(Contract):
    """A press or a finite train of identical presses on the local timeline."""

    control: LiveDispatchControl
    at_ms: int = Field(default=0, ge=0, le=30000)
    duration_ms: int = Field(default=90, ge=30, le=30000)
    count: int = Field(default=1, ge=1, le=64)
    every_ms: int | None = Field(default=None, ge=60, le=30000,
        description='For count > 1, time between press starts. Leave at least 30 ms to release.')

    @model_validator(mode='after')
    def valid_sequence(self):
        if (self.count > 1) != (self.every_ms is not None):
            raise ValueError('Specify count > 1 and every_ms together.')
        if self.every_ms is not None and self.every_ms < self.duration_ms + 30:
            raise ValueError('Each repeated press requires a release of at least 30 ms.')
        return self

    def windows(self):
        for index in range(self.count):
            start = self.at_ms + index * (self.every_ms or 0)
            yield start, start + self.duration_ms

    def pressed(self, ms: float, *, starts_from: int = 0) -> bool:
        if not self.at_ms <= ms < self.end_ms:
            return False
        if self.every_ms is None:
            return self.at_ms >= starts_from
        index, age = divmod(ms - self.at_ms, self.every_ms)
        return self.at_ms + index * self.every_ms >= starts_from and age < self.duration_ms

    def pressed_at(self, origin: float, now: float, *, offset_ms: int = 0, starts_from: int = 0) -> bool:
        """True when monotonic clock `now` lies in [origin + (offset_ms + start)/1000, ... + end/1000)."""
        if now < origin + (offset_ms + self.at_ms) / 1000 or now >= origin + (offset_ms + self.end_ms) / 1000:
            return False
        if self.every_ms is None:
            return self.at_ms >= starts_from
        step_ms = self.every_ms
        index = int(((now - origin) * 1000.0 - (offset_ms + self.at_ms)) // step_ms)
        index = max(0, min(self.count - 1, index))
        while index > 0 and now < origin + (offset_ms + self.at_ms + index * step_ms) / 1000:
            index -= 1
        while index + 1 < self.count and now >= origin + (offset_ms + self.at_ms + (index + 1) * step_ms) / 1000:
            index += 1
        start_ms = self.at_ms + index * step_ms
        return start_ms >= starts_from and now < origin + (offset_ms + start_ms + self.duration_ms) / 1000

    @property
    def end_ms(self) -> int:
        return self.at_ms + self.duration_ms + (self.count - 1) * (self.every_ms or 0)


class ActionChunk(Contract):
    """Short timed combat/movement sequence executed continuously by the local cerebellum.

    Supports simultaneous inputs (e.g. hold mouse_right guard while pressing mouse_left,
    or shift+a side-dodge) and chained combos (light-light-heavy-dodge cancel).
    """

    steps: list[ChunkAction] = Field(min_length=1, max_length=16)
    repeat: bool = False
    repeat_from_ms: int = Field(default=0, ge=0, le=30000,
        description='Loop presses starting at or after this step. Earlier holds finish once, even across the boundary.')
    interval_ms: int = Field(default=0, ge=0, le=30000)
    preempt_movement: bool = False

    @model_validator(mode='after')
    def validate_timeline(self, info):
        intervals: dict[str, list[tuple[int, int]]] = {}
        for step in self.steps:
            intervals.setdefault(step.control, []).extend(step.windows())
        if self.repeat_from_ms:
            times = [window for group in intervals.values() for window in group]
            if not self.repeat or not any(start == self.repeat_from_ms for start, _ in times):
                raise ValueError('repeat_from_ms must start a step in a repeating chunk.')
        for control, holds in intervals.items():
            holds.sort()
            if any(start < end for (_, end), (start, _) in zip(holds, holds[1:])):
                raise ValueError(f'Overlapping chunk steps for control {control!r}.')
        for left, right in validation_directions(info).opposing:
            moves = sorted(intervals.get(left, []) + intervals.get(right, []))
            if any(start < end for (_, end), (start, _) in zip(moves, moves[1:])):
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

    def _steps_from(self, first_ms: int, origin_ms: int) -> list[ChunkAction]:
        steps = []
        for step in self.steps:
            starts = [start for start, _ in step.windows() if start >= first_ms]
            if starts:
                steps.append(ChunkAction(control=step.control, at_ms=starts[0] - origin_ms,
                                         duration_ms=step.duration_ms, count=len(starts),
                                         every_ms=step.every_ms if len(starts) > 1 else None))
        return steps

    def loop_only(self) -> ActionChunk:
        """Restart at the repeat boundary without replaying one-time inputs."""
        if not self.repeat:
            raise ValueError('A finite sequence has no repeating section.')
        offset = self.repeat_from_ms
        return ActionChunk(steps=self._steps_from(offset, offset), repeat=True,
                           interval_ms=self.cycle_ms - offset, preempt_movement=self.preempt_movement)

    def pending_after(self, elapsed_ms: float) -> ActionChunk | None:
        """A deferred reaction keeps future starts, never re-presses a currently held key."""
        if self.repeat:
            raise ValueError('Only a finite response can be suspended.')
        steps = self._steps_from(int(elapsed_ms) + 1, int(elapsed_ms))
        return ActionChunk(steps=steps, preempt_movement=self.preempt_movement) if steps else None


class CombatReflex(Contract):
    """Local sub-15ms defensive reflexes executed without waiting for cloud System 2."""

    on_hit: Literal['release', 'continue', 'chunk'] = Field(default='continue', description=(
        'On a sustained status change, continue by default. Release ends only the current drive.button '
        'pulses. Chunk requests a local response.'))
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
