"""125Hz local ActionChunk timeline executor for combos, overlapping inputs, and combat reflexes."""
from __future__ import annotations

from dataclasses import dataclass

from .action_space import ActionChunk


@dataclass
class ActiveChunkState:
    chunk: ActionChunk
    started_at: float
    is_reflex: bool
    reason: str
    completed_cycles: int = 0


class ChunkRunner:
    """Evaluate active combat action chunks and urgent local defensive reflexes at tick rate."""

    def __init__(self) -> None:
        self.base: ActiveChunkState | None = None
        self.reflex: ActiveChunkState | None = None
        self.chunks_completed = 0
        self.reflex_triggers = 0
        self.last_reflex_reason: str | None = None
        self._last_hit_reflex_at = -1e9
        self._last_threat_reflex_at = -1e9

    def clear(self) -> None:
        self.base = None
        self.reflex = None

    def set_policy_chunk(self, chunk: ActionChunk | None, now: float) -> None:
        if chunk is None:
            self.base = None
            return
        # Preserve cycle phase if System 2 re-emits the exact same repeating combat chunk.
        if self.base is not None and self.base.chunk == chunk and chunk.repeat:
            return
        self.base = ActiveChunkState(chunk=chunk, started_at=now, is_reflex=False, reason='policy')

    def trigger_reflex(self, chunk: ActionChunk, reason: str, now: float, *, cooldown_ms: int) -> bool:
        last = self._last_hit_reflex_at if reason == 'hit_reflex' else self._last_threat_reflex_at
        if (now - last) * 1000.0 < cooldown_ms:
            return False
        if reason == 'hit_reflex':
            self._last_hit_reflex_at = now
        else:
            self._last_threat_reflex_at = now
        self.reflex = ActiveChunkState(chunk=chunk, started_at=now, is_reflex=True, reason=reason)
        self.reflex_triggers += 1
        self.last_reflex_reason = reason
        return True

    def _sample_state(self, state: ActiveChunkState, now: float) -> tuple[set[str], bool, bool]:
        """Return (active_controls, finished, preempt_movement)."""
        elapsed_ms = (now - state.started_at) * 1000.0
        chunk = state.chunk
        if elapsed_ms < 0.0:
            return set(), False, chunk.preempt_movement
        if chunk.repeat:
            cycle = chunk.cycle_ms
            cycles = int(elapsed_ms // cycle)
            if cycles > state.completed_cycles:
                self.chunks_completed += cycles - state.completed_cycles
                state.completed_cycles = cycles
            phase_ms = elapsed_ms % cycle
        else:
            if elapsed_ms >= chunk.duration_ms:
                self.chunks_completed += 1
                return set(), True, False
            phase_ms = elapsed_ms

        active = {
            step.control
            for step in chunk.steps
            if step.at_ms <= phase_ms < step.end_ms
        }
        return active, False, chunk.preempt_movement

    def active_controls(self, now: float) -> tuple[set[str], bool]:
        """Return (controls_to_hold_now, suppress_base_movement)."""
        if self.reflex is not None:
            controls, finished, preempt = self._sample_state(self.reflex, now)
            if not finished:
                return controls, preempt
            self.reflex = None
        if self.base is not None:
            controls, finished, preempt = self._sample_state(self.base, now)
            if finished:
                self.base = None
                return set(), False
            return controls, preempt
        return set(), False

    @property
    def active_label(self) -> str | None:
        if self.reflex is not None:
            return f'reflex:{self.reflex.reason}'
        if self.base is not None:
            return 'chunk:repeat' if self.base.chunk.repeat else 'chunk:oneshot'
        return None
