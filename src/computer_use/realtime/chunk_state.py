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
        return self.action_end + (self.cue.recovery_ms / 1000 if self.cue else 0.)

    def repeated_tail(self, now: float, exclude: str) -> bool:
        """Only cancel redundant repeats after the first dispatched pulse has ended, or a
        resource-bar recovery cue whose initial distinct controls have all already fired."""
        if not self.cue or not self.event or now >= self.action_end:
            return False
        first = self.chunk.steps[0]
        if first.control != exclude and self.chunk.controls_used() == {first.control}:
            return (self.event['presses'].get(first.control, 0) > 0
                    and (now-self.started_at)*1000 >= first.at_ms+first.duration_ms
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
