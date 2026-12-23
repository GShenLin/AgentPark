"""Per-move multi-beat counter playbooks (e.g. block hit 1 -> dodge hit 2).

Allows each recognized Move to own its own authorized single- or multi-beat
ActionChunk counter timeline instead of sharing one global single-key GuardPlan.
Analysis layers may only propose counters (authorized=False); only the live
Actor may authorize or install them onto live execution.
"""
from __future__ import annotations

from pydantic import Field, model_validator

from .action_space import ActionChunk, ChunkAction, LiveDispatchControl
from .policy import Contract

MAX_COUNTER_BEATS = 6


class CounterBeat(Contract):
    """One timed beat inside a per-move counter sequence."""

    control: LiveDispatchControl
    companion: LiveDispatchControl | None = None
    at_ms: int = Field(default=0, ge=0, le=3000, description='Offset in ms from the first beat onset (0 for beat 1).')
    hold_ms: int = Field(default=140, ge=30, le=3000)

    @model_validator(mode='after')
    def valid_chord(self, info):
        if self.companion is not None:
            from .directions import validation_directions
            if self.companion == self.control or any(
                {a, b} == {self.control, self.companion} for a, b in validation_directions(info).opposing
            ):
                raise ValueError('Choose distinct compatible controls for a counter beat.')
        return self

    @property
    def controls(self) -> set[str]:
        return {self.control, self.companion} if self.companion else {self.control}


class CounterFallback(Contract):
    control: LiveDispatchControl
    companion: LiveDispatchControl | None = None
    hold_ms: int = Field(default=150, ge=30, le=3000)

    @model_validator(mode='after')
    def valid_chord(self, info):
        if self.companion is not None:
            from .directions import validation_directions
            if self.companion == self.control or any(
                {a, b} == {self.control, self.companion} for a, b in validation_directions(info).opposing
            ):
                raise ValueError('Choose distinct compatible controls for a fallback chord.')
        return self

    @property
    def controls(self) -> set[str]:
        return {self.control, self.companion} if self.companion else {self.control}

    def response(self, directions) -> ActionChunk:
        return ActionChunk.model_validate(
            dict(preempt_movement=True, steps=[
                dict(control=c, at_ms=0, duration_ms=self.hold_ms)
                for c in (self.companion, self.control) if c
            ]),
            context={'directions': directions},
        )


class MoveCounter(Contract):
    """Authorized (or proposed) multi-beat counter bound to a specific Move."""

    beats: list[CounterBeat] = Field(min_length=1, max_length=MAX_COUNTER_BEATS)
    earliest_ms: int = Field(ge=30, le=1500)
    latest_ms: int = Field(ge=0, le=1400)
    interrupt: bool = True
    fallback: CounterFallback | None = None
    reason: str = Field(default='', max_length=160)
    authorized: bool = False

    @model_validator(mode='after')
    def validate_timeline(self):
        if self.latest_ms > self.earliest_ms:
            raise ValueError('earliest_ms must be at least latest_ms.')
        if self.beats[0].at_ms != 0:
            raise ValueError('First counter beat must start at at_ms=0.')
        # Validate that beats compile cleanly into a non-overlapping ActionChunk.
        self._compile_steps()
        return self

    def _compile_steps(self) -> list[ChunkAction]:
        steps: list[ChunkAction] = []
        for beat in self.beats:
            if beat.companion:
                steps.append(ChunkAction(control=beat.companion, at_ms=beat.at_ms, duration_ms=beat.hold_ms))
            steps.append(ChunkAction(control=beat.control, at_ms=beat.at_ms, duration_ms=beat.hold_ms))
        return steps

    @property
    def control(self) -> str:
        return self.beats[0].control

    @property
    def companion(self) -> str | None:
        return self.beats[0].companion

    @property
    def hold_ms(self) -> int:
        return self.beats[0].hold_ms

    @property
    def primary_controls(self) -> set[str]:
        return self.beats[0].controls

    @property
    def controls(self) -> set[str]:
        used: set[str] = set()
        for beat in self.beats:
            used.update(beat.controls)
        if self.fallback:
            used.update(self.fallback.controls)
        return used

    @property
    def multi_beat(self) -> bool:
        return len(self.beats) > 1

    def response(self, directions) -> ActionChunk:
        return ActionChunk.model_validate(
            dict(preempt_movement=True, steps=[s.model_dump() for s in self._compile_steps()]),
            context={'directions': directions},
        )


class CounterProposal(Contract):
    """Structured per-move counter proposal from analysis or direct Actor authorship."""

    move_id: int = Field(ge=1)
    beats: list[CounterBeat] = Field(min_length=1, max_length=MAX_COUNTER_BEATS)
    earliest_ms: int = Field(ge=30, le=1500)
    latest_ms: int = Field(ge=0, le=1400)
    interrupt: bool = True
    fallback_control: str | None = None
    fallback_companion: str | None = None
    fallback_hold_ms: int | None = Field(default=None, ge=30, le=3000)
    reason: str = Field(min_length=1, max_length=160)

    def to_move_counter(self, controls, *, authorized: bool = False) -> MoveCounter | None:
        allowed = set(controls)
        for beat in self.beats:
            if not beat.controls.issubset(allowed):
                return None
        fallback = None
        if self.fallback_control is not None:
            if self.fallback_control not in allowed:
                return None
            if self.fallback_companion is not None and self.fallback_companion not in allowed:
                return None
            try:
                fallback = CounterFallback(
                    control=self.fallback_control,
                    companion=self.fallback_companion,
                    hold_ms=self.fallback_hold_ms or 150,
                )
            except Exception:
                return None
        try:
            # Ensure beat 0 starts at 0 and beats are ordered by at_ms.
            ordered = sorted(self.beats, key=lambda b: b.at_ms)
            if ordered[0].at_ms != 0:
                shift = ordered[0].at_ms
                ordered = [b.model_copy(update={'at_ms': b.at_ms - shift}) for b in ordered]
            counter = MoveCounter(
                beats=ordered,
                earliest_ms=self.earliest_ms,
                latest_ms=self.latest_ms,
                interrupt=self.interrupt,
                fallback=fallback,
                reason=self.reason,
                authorized=authorized,
            )
            # Validate compiled ActionChunk has no same-control overlap.
            ActionChunk(steps=counter._compile_steps(), preempt_movement=True)
            return counter
        except Exception:
            return None
