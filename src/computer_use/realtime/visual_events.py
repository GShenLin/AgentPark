"""Writer-owned observations for the Actor. No device or policy lifecycle access."""
from collections import deque
from dataclasses import dataclass
from threading import Event
from typing import Literal


VisualKind = Literal['gauge', 'gauge_lost', 'observation_lost', 'prior_terminal_view', 'terminal_view_exited',
                     'cue', 'icon', 'status_changed', 'tracking_lost', 'tracking_diverged', 'reacquired',
                     'stillness', 'arrived', 'route_check', 'damage', 'prompt_absent', 'prompt_changed']
COMBAT_VISUAL_KINDS = frozenset({
    'damage', 'gauge', 'gauge_lost', 'observation_lost', 'cue', 'icon', 'status_changed',
})


@dataclass(frozen=True)
class ConfirmedStateChange:
    """Verified post-capture state change (meter loss or status change) on a sensor frame."""

    kind: Literal['damage', 'status_changed']
    frame: int
    policy: int
    onset_frame: int | None = None
    onset_ms: int | None = None
    confirmed_ms: int | None = None
    received_ms: int | None = None
    before: float | None = None
    after: float | None = None

    def to_dict(self) -> dict:
        row: dict = dict(kind=self.kind, frame=self.frame, policy=self.policy)
        if self.onset_frame is not None:
            row['onset_frame'] = self.onset_frame
        if self.onset_ms is not None:
            row['onset_ms'] = self.onset_ms
        if self.confirmed_ms is not None:
            row['confirmed_ms'] = self.confirmed_ms
        if self.received_ms is not None:
            row['received_ms'] = self.received_ms
        if self.before is not None:
            row['before'] = self.before
        if self.after is not None:
            row['after'] = self.after
        return row


class VisualEvents:
    def __init__(self):
        self.history = deque(maxlen=96)
        self.state_changes: deque[ConfirmedStateChange] = deque(maxlen=64)
        self.urgent = False
        self.review = Event()
        self.review_frame: int | None = None
        self.superseded_by = None
        self.delivered = 0
        self.count = 0
        self.last_gauge_loss = -1
        self.last_observation_loss = -1
        self.last_stillness_invalidation = -1
        self.last_route_check = -1
        self.last_terminal_view = -1
        self.last_terminal_exit = -1
        self.last_state_change_frame = -1

    def record_state_change(self, change: ConfirmedStateChange) -> bool:
        """Record a verified state change without cancelling in-flight reviews or mutating visual history."""
        if self.state_changes:
            last = self.state_changes[-1]
            if (last.kind == change.kind and last.frame == change.frame
                    and last.onset_frame == change.onset_frame
                    and last.confirmed_ms == change.confirmed_ms):
                return False
        self.state_changes.append(change)
        self.last_state_change_frame = max(self.last_state_change_frame, change.frame)
        return True

    def state_changes_after(self, source_frame: int, *,
                            through_frame: int | None = None) -> tuple[ConfirmedStateChange, ...]:
        """Return verified state changes strictly after source_frame (never same-frame or earlier)."""
        if source_frame < 0 or self.last_state_change_frame <= source_frame:
            return ()
        return tuple(
            change for change in self.state_changes
            if change.frame > source_frame
            and (through_frame is None or change.frame <= through_frame)
        )

    def expired(self, source_frame: int, *, measuring: bool, tracking: bool,
                combat: bool = False) -> str | None:
        """Recheck dependencies of an unpublished action. Never interrupt the writer."""
        if measuring and self.last_gauge_loss > source_frame:
            return 'gauge_lost'
        if combat and self.last_observation_loss > source_frame:
            return 'observation_lost'
        if self.last_terminal_exit > source_frame and self.last_terminal_exit >= self.last_terminal_view:
            return 'terminal_view_exited'
        if self.last_terminal_view > source_frame:
            return 'prior_terminal_view'
        if self.last_stillness_invalidation > source_frame:
            return 'stillness'
        if self.last_route_check > source_frame:
            return 'route_check'
        if tracking:
            for row in reversed(self.history):
                if row['frame'] <= source_frame:
                    break
                if row['kind'] in ('tracking_lost', 'tracking_diverged'):
                    return row['kind']
        return None

    def invalidate_review(self, kind: VisualKind, *, frame: int | None = None) -> None:
        """Retire an in-flight review based on pre-event frames without forcing an immediate wake."""
        # Only a requested review refresh or an explicit Actor branch can
        # retire the old picture. The control epoch is never touched here.
        if kind == 'stillness' and frame is not None:
            self.last_stillness_invalidation = max(self.last_stillness_invalidation, frame)
        elif kind == 'route_check' and frame is not None:
            self.last_route_check = max(self.last_route_check, frame)
        elif kind == 'observation_lost' and frame is not None:
            self.last_observation_loss = max(self.last_observation_loss, frame)
        elif kind == 'prior_terminal_view' and frame is not None:
            self.last_terminal_view = max(self.last_terminal_view, frame)
        elif kind == 'terminal_view_exited' and frame is not None:
            self.last_terminal_exit = max(self.last_terminal_exit, frame)
            self.last_terminal_view = max(self.last_terminal_view, frame)
        self.superseded_by = kind
        self.review.set()
        self.review = Event()
        self.review_frame = None

    def publish(self, kind: VisualKind, signal, policy: int, *, effect: str,
                urgent: bool = True, refresh_review: bool = False, cutoff_frame: int | None = None):
        self.count += 1
        bound = signal.seq if cutoff_frame is None else cutoff_frame
        if kind == 'gauge_lost':
            self.last_gauge_loss = signal.seq
        elif kind == 'observation_lost':
            self.last_observation_loss = max(self.last_observation_loss, signal.seq)
        elif kind == 'prior_terminal_view':
            self.last_terminal_view = max(self.last_terminal_view, bound)
        elif kind == 'terminal_view_exited':
            self.last_terminal_exit = max(self.last_terminal_exit, bound)
            self.last_terminal_view = max(self.last_terminal_view, bound)
        self.history.append(dict(number=self.count, frame=signal.seq, policy=policy, kind=kind,
                                 effect=effect, urgent=urgent, refresh_review=refresh_review))
        self.urgent |= urgent
        if refresh_review:
            self.invalidate_review(kind, frame=bound)

    def has_urgent_combat_since(self, after: int, *, policy: int) -> bool:
        """True if a confirmed urgent combat event for this policy arrived after `after`."""
        if after >= self.count:
            return False
        for row in reversed(self.history):
            if row['number'] <= after:
                break
            if (row['policy'] == policy and (row['urgent'] or row['refresh_review'])
                    and row['kind'] in COMBAT_VISUAL_KINDS):
                return True
        return False

    def for_tactics(self, after: int, policy: int, frame: int) -> tuple[dict, ...]:
        # The main Actor and the short Actor see different frames and acknowledge independently.
        if after == self.count:
            return ()
        return tuple(row for row in self.history if row['number'] > after and row['policy'] == policy
                     and row['frame'] <= frame and row['kind'] not in (
                         'stillness', 'route_check', 'prior_terminal_view', 'terminal_view_exited',
                         'prompt_absent', 'prompt_changed',
                     )
                     and (row['urgent'] or row['kind'] == 'gauge'))

    def pending(self):
        return [row for row in self.history if row['number'] > self.delivered]

    def begin_review(self, frame_seq: int) -> Event:
        self.review_frame = frame_seq
        return self.review

    def clear_review(self, review: Event | None = None) -> None:
        if review is None or self.review is review:
            self.review_frame = None

    def acknowledge(self):
        self.delivered = self.count
        self.urgent = False
