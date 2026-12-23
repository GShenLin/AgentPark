"""Revalidate blocked threshold crossings against subsequent images."""
from __future__ import annotations

from dataclasses import dataclass

from .color_cues import ColorCue, CueEdge


@dataclass(frozen=True)
class Crossing:
    cue: ColorCue
    frame: int
    captured: float
    eligible: float
    previous: dict | None = None
    origin_frame: int | None = None

    @property
    def source_frame(self) -> int:
        return self.frame if self.origin_frame is None else self.origin_frame


class CueRechecks:
    """Keep evidence of a crossing, never queue a control or replay a past press."""

    def __init__(self):
        self.pending: dict[int, Crossing] = {}

    def clear(self):
        self.pending.clear()

    def retire_before(self, before_frame: int) -> int:
        """Remove pending rechecks and retries whose originating crossing predates before_frame."""
        stale = [index for index, crossing in self.pending.items() if crossing.source_frame < before_frame]
        for index in stale:
            del self.pending[index]
        return len(stale)

    def blocked(self, cue: ColorCue, index: int, signal, *, ready_at: float | None):
        if cue.recheck_below_ms:
            due = max(signal.captured, ready_at) if ready_at is not None else signal.captured
            if due <= signal.captured + cue.recheck_below_ms/1000:
                self.pending[index] = Crossing(cue, signal.seq, signal.captured, due)

    def triggered(self, cue: ColorCue, index: int, signal, now: float, event: dict, crossing: Crossing | None):
        if not cue.retry_below:
            return
        previous = crossing.previous if crossing else None
        event['attempt'] = previous['attempt'] + 1 if previous else 1
        if event['attempt'] <= cue.retry_below:
            due = now + cue.cooldown_ms/1000
            origin_frame = crossing.source_frame if crossing is not None else signal.seq
            self.pending[index] = Crossing(cue, signal.seq, signal.captured, due, event, origin_frame=origin_frame)

    @staticmethod
    def _confirmed(index: int, crossing: Crossing) -> bool:
        previous = crossing.previous
        if previous is None:
            return True
        observed = previous.get('observed_bars', {}).get(index)
        return bool(previous['state'] == 'finished' and previous['presses']
                    and observed and (observed['after'] > 0 or crossing.cue.anchored)
                    and observed['after'] < crossing.cue.below)

    def candidates(self, cues: list[ColorCue], signal, priority: int) -> list[tuple[CueEdge, Crossing | None]]:
        actual = signal.match.cue_edges
        candidates = [(edge, None) for edge in actual]
        if not self.pending:
            return candidates

        for edge in actual:
            self.pending.pop(edge.index, None)
        values = dict(signal.match.response_levels)
        for index, crossing in tuple(self.pending.items()):
            cue = crossing.cue
            level = values.get(index)
            if index >= len(cues) or cues[index] != cue or level is None or (
                    level == 0 and not cue.anchored) or level >= cue.below:
                del self.pending[index]
                continue
            origin = crossing.eligible if crossing.previous else crossing.captured
            if cue.recheck_below_ms and signal.captured > origin + cue.recheck_below_ms/1000:
                del self.pending[index]
                continue
            if signal.captured < crossing.eligible or signal.captured <= crossing.captured:
                continue
            if not self._confirmed(index, crossing):
                del self.pending[index]
                continue
            if priority <= cue.priority:
                candidates.append((CueEdge(index), crossing))
            elif not cue.recheck_below_ms:
                del self.pending[index]
        candidates.sort(key=lambda item: (-cues[item[0].index].priority, item[0].index))
        return candidates
