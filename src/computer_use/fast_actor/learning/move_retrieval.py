"""Every known identity is searched. Actor focus selects the detailed feedback context."""
from collections import deque

from ...realtime.move_clock import MoveClock


class MoveRetrieval:
    def __init__(self, moves):
        self.pinned = ()
        self.events = deque(maxlen=64)
        self.clock = MoveClock(moves)

    def context(self, memory):
        # Keep the full index while expanding the relevant observations and experiments.
        focus = set(self.pinned) | set(self.clock.cooldown)
        details = (m for m in self.clock.moves.values() if m.number in focus or m.validated)
        return dict(identities=memory.index(), focus=self.pinned, evidence=memory.describe(details))

    def refresh(self, moves):
        prior = self.clock
        current = MoveClock(moves)
        self.pinned = tuple(i for i in self.pinned if i in current.moves)
        current.history = prior.history.copy()
        current.segment = prior.segment
        current.appearance = prior.appearance
        current.cooldown = prior.cooldown.copy()
        current.weak_until = prior.weak_until
        current.next_probe = prior.next_probe
        current.experimenting = prior.experimenting
        current.phases.history = prior.phases.history
        current.phases.stage = prior.phases.stage
        current.phases.proposals = prior.phases.proposals
        current.phases.segment = prior.phases.segment
        self.clock = current

    def recall(self, ids, frame):
        if any(i not in self.clock.moves for i in ids):
            raise ValueError('Unknown motor identity.')
        if len(ids) != len(set(ids)):
            raise ValueError('Duplicate motor identity.')
        before = self.pinned
        self.pinned = tuple(ids)
        self.events.append(dict(frame=frame, requested=list(ids), before=list(before),
                                active=list(self.clock.moves)))
