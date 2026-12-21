"""Actor-directed movement across visual reviews, measured at the single input writer."""
from __future__ import annotations

from collections import deque
from math import ceil
from statistics import median


def timing_hint(delays, remaining_ms):
    """Recent observed response latency rather than a fixed duration for every environment."""
    if not delays:
        return None
    recent = sorted(delays[-12:])
    midpoint = round(median(recent))
    result = dict(samples=len(recent), median_ms=midpoint, p90_ms=recent[ceil(.9*len(recent))-1])
    if remaining_ms is not None:
        result['estimated_wait_after_release_ms'] = max(0, midpoint-remaining_ms)
    return result


class Travel:
    """Count actual gaps only between successive movement requests. No synthetic presses."""

    def __init__(self):
        self.history = deque(maxlen=256)
        self.keys = frozenset()
        self.policy = self.prior = None
        self.held_since = self.last_end = None
        self.waiting = self.stopped = self.resumed = False
        self.stops = 0
        self.interruptions = deque(maxlen=256)

    def activate(self, generation, drive, movement, now):
        keys = frozenset(drive.keys).intersection(movement)
        if drive.travel and not keys:
            # The Actor can identify travel even before directional bindings are learned.
            keys = frozenset(drive.keys)
        self.prior = self.policy if self.keys and keys else None
        self.policy = generation
        self.waiting = self.prior is not None and (self.held_since is not None or self.last_end is not None)
        if not self.waiting:
            self.last_end = None
        elif self.held_since is not None:
            self.last_end = now
        self.keys = keys
        self.held_since = None
        self.stopped = self.resumed = False

    def reset(self):
        self.keys = frozenset()
        self.held_since = self.last_end = None
        self.waiting = self.stopped = self.resumed = False

    def resume(self, now: float) -> bool:
        """Resume travel keys at most once per policy after an Actor-authored stillness detour finishes."""
        if not self.stopped or self.resumed or not self.keys:
            return False
        self.stopped = False
        self.resumed = True
        self.held_since = None
        self.last_end = now
        return True

    def observe(self, down, now):
        if self.keys.intersection(down):
            if self.held_since is None:
                if self.waiting:
                    self.history.append(dict(previous=self.prior, policy=self.policy,
                                             gap_ms=max(0, round((now-self.last_end)*1000))))
                    self.waiting = False
                self.held_since = now
                self.last_end = None
        elif self.held_since is not None:
            self.held_since = None
            self.last_end = now

    def on_stillness(self, drive, signal, turning_until, *, chunks, busy, now,
                     allow_sustained: bool = True) -> tuple[bool, bool]:
        """Stop movement on wall-collision stillness. Returns (stopped_now, started_reflex)."""
        # The optical-flow detector compares a full stationary interval. Only accept a
        # measurement made during this policy's uninterrupted motion, after any camera turn.
        sustained_move = bool(
            allow_sustained and self.keys
            and (drive.keys_ms is None or drive.keys_ms >= 900)
        )
        if (not self.stopped and (drive.travel or sustained_move) and not busy and signal.match.stuck
                and signal.match.generation == self.policy and self.held_since is not None
                and signal.captured >= max(self.held_since, turning_until)+STILLNESS_SECONDS):
            self.stops += 1
            self.stopped = True
            event = dict(frame=signal.seq, policy=self.policy, state='stopped', presses={},
                         age_ms=round((now-signal.captured)*1000, 2),
                         held_ms=round((signal.captured-self.held_since)*1000))
            self.interruptions.append(event)
            if response := drive.on_stillness:
                if not self.resumed:
                    event.update(control=response.steps[0].control, state='active')
                    if chunks.trigger_reflex(response, 'stillness', now, cooldown_ms=0, event=event):
                        return True, True
                    event['state'] = 'not_started'
            return True, False
        return False, False


STILLNESS_SECONDS = .45
