"""Writer-owned observations for the Actor. No device or policy lifecycle access."""
from collections import deque
from threading import Event
from typing import Literal


VisualKind = Literal['gauge', 'gauge_lost', 'cue', 'icon', 'status_changed',
                     'tracking_lost', 'tracking_diverged', 'reacquired', 'stillness',
                     'arrived', 'damage']


class VisualEvents:
    def __init__(self):
        self.history = deque(maxlen=96)
        self.urgent = False
        self.review = Event()
        self.superseded_by = None
        self.delivered = 0
        self.count = 0
        self.last_gauge_loss = -1

    def expired(self, source_frame: int, *, measuring: bool, tracking: bool) -> str | None:
        """Recheck dependencies of an unpublished action. Never interrupt the writer."""
        if measuring and self.last_gauge_loss > source_frame:
            return 'gauge_lost'
        if tracking:
            for row in reversed(self.history):
                if row['frame'] <= source_frame:
                    break
                if row['kind'] in ('tracking_lost', 'tracking_diverged'):
                    return row['kind']
        return None

    def publish(self, kind: VisualKind, signal, policy: int, *, effect: str,
                urgent: bool = True, refresh_review: bool = False):
        self.count += 1
        if kind == 'gauge_lost':
            self.last_gauge_loss = signal.seq
        self.history.append(dict(number=self.count, frame=signal.seq, policy=policy, kind=kind,
                                 effect=effect, urgent=urgent, refresh_review=refresh_review))
        self.urgent |= urgent
        if refresh_review:
            # Only a requested review refresh or an explicit Actor branch can
            # retire the old picture. The control epoch is never touched here.
            self.superseded_by = kind
            self.review.set()
            self.review = Event()

    def for_tactics(self, after: int, policy: int, frame: int) -> tuple[dict, ...]:
        # The main Actor and the short Actor see different frames and acknowledge independently.
        if after == self.count:
            return ()
        return tuple(row for row in self.history if row['number'] > after and row['policy'] == policy
                     and row['frame'] <= frame and row['kind'] != 'stillness'
                     and (row['urgent'] or row['kind'] == 'gauge'))

    def pending(self):
        return [row for row in self.history if row['number'] > self.delivered]

    def acknowledge(self):
        self.delivered = self.count
        self.urgent = False
