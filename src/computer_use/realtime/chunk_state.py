"""One in-progress chunk and the time boundaries that separate actions from recovery."""
from __future__ import annotations

from dataclasses import dataclass, field

from .action_space import ActionChunk
from .color_cues import ColorCue


@dataclass
class ActiveChunkState:
    chunk: ActionChunk
    started_at: float
    is_reflex: bool
    reason: str
    completed_cycles: int = 0
    cue: ColorCue | None = None
    event: dict | None = None
    pause_budget: float = 0.
    skip_opening: bool = False
    clear_since: float | None = None
    cleared_at: float | None = None
    priority_until: float = 0.
    admitted: bool = True
    wait_ms: int | None = None
    generation: int | None = None
    admission: dict | None = None
    retrigger: set[str] = field(default_factory=set)
    step_roles: tuple[tuple[int, str], ...] = ()
    active_step_roles: dict[str, tuple[int, str]] = field(default_factory=dict)
    parent_reflex: ActiveChunkState | None = None
    source_frame: int = -1
    requires_unchanged: bool = False
    requires_prompt: bool = False
    prompt_control: str | None = None
    prompt_verified: bool = False
    prompt_hold_since: float | None = None
    prompt_first_absent_frame: int | None = None
    prompt_first_absent_ms: int | None = None
    observed_ms: int | None = None
    activated_ms: int | None = None
    dispatched_presses: dict[str, int] = field(default_factory=dict)
    first_press_ms: int | None = None
    first_press_deadline: float | None = None
    first_press_completed: bool = False
    first_beat_yielded: bool = False
    cooldown_id: str = ''
    cooldown_at: float | None = None
    previous_cooldown_at: float | None = None

    @property
    def first_step_at_ms(self) -> int:
        return min((step.at_ms for step in self.chunk.steps), default=0)

    @property
    def has_later_beats(self) -> bool:
        return any(beat > 0 for beat, _ in self.step_roles)

    def is_first_press_key(self, key: str) -> bool:
        """True when pressing key satisfies the beat-0 primary start requirement."""
        if not self.step_roles:
            return True
        role_info = self.active_step_roles.get(key)
        if role_info is not None:
            return role_info == (0, 'primary')
        return any(
            idx < len(self.step_roles) and step.control == key and self.step_roles[idx] == (0, 'primary')
            for idx, step in enumerate(self.chunk.steps)
        )

    def is_beat0_key(self, key: str) -> bool:
        """True when key belongs to beat 0 (or an unroled single-phase timed chunk)."""
        if not self.step_roles:
            return True
        role_info = self.active_step_roles.get(key)
        if role_info is not None:
            return role_info[0] == 0
        return any(
            idx < len(self.step_roles) and step.control == key and self.step_roles[idx][0] == 0
            for idx, step in enumerate(self.chunk.steps)
        )

    def mark_press_completed(self, key: str) -> None:
        if not self.first_press_completed and self.is_first_press_key(key):
            self.first_press_completed = True

    def beat0_expired(self, at: float) -> bool:
        return (
            self.first_press_deadline is not None
            and not self.first_press_completed
            and at > self.first_press_deadline
        )

    def past_first_press_deadline(self, at: float) -> bool:
        return self.beat0_expired(at) and not (self.has_later_beats and self.first_beat_yielded)

    @property
    def has_dispatched_press(self) -> bool:
        return bool(
            self.dispatched_presses
            or (self.event and (self.event.get('presses') or self.event.get('shared_presses')))
        )

    def priority_at(self, now: float) -> int:
        if self.cue and self.cleared_at is None and now < self.priority_until:
            return self.cue.priority
        return 0

    def outcome(self, status):
        if self.event is not None:
            self.event['state'] = status

    @property
    def action_end(self):
        if self.cleared_at is not None:
            return self.cleared_at
        return self.started_at + self.chunk.duration_ms / 1000

    @property
    def recovery_end(self):
        if not self.cue:
            return self.action_end
        if self.cleared_at is not None:
            return self.cleared_at + self.cue.recovery_ms / 1000
        # One deadline from the original onset avoids rounding the hold and recovery separately.
        return self.started_at + (self.chunk.duration_ms + self.cue.recovery_ms) / 1000

    def repeated_tail(self, now: float, exclude: str) -> bool:
        """Only cancel redundant repeats after the first dispatched pulse has ended, or a
        resource-bar recovery cue whose initial distinct controls have all already fired."""
        if not self.cue or not self.event or now >= self.action_end:
            return False
        first = self.chunk.steps[0]
        if first.control != exclude and self.chunk.controls_used() == {first.control}:
            return (self.event['presses'].get(first.control, 0) > 0
                    and now >= self.started_at + (first.at_ms + first.duration_ms) / 1000
                    and sum(step.count for step in self.chunk.steps) > 1)
        if self.cue.pattern == 'left_bar' and (now - self.started_at) >= 0.35:
            used = self.chunk.controls_used()
            if exclude not in used and used.issubset(self.event.get('presses', {})):
                return True
        return False

    def allow_response(self, now, event):
        """Only a finished cue's recovery can share a timeslot with a new actor response."""
        if not self.cue or self.chunk.repeat or now < self.action_end:
            event.update(state='busy', blocked_by=self.reason,
                         active_ms=max(0, round((self.action_end-now)*1000)))
            if self.event and 'frame' in self.event:
                event['blocked_by_frame'] = self.event['frame']
            return False
        event['during_recovery_ms'] = max(0, round((self.recovery_end-now)*1000))
        if self.event and 'frame' in self.event:
            event['recovery_of_frame'] = self.event['frame']
        return True
