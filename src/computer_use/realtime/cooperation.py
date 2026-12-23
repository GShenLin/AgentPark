"""Live co-play arbitration. No new hooks, device access or additional input authority."""
from __future__ import annotations

from collections import Counter, deque

from ..contracts import ComputerUseError
from .player_evidence import ActorTimeline, PlayerTimeline, compact_actions
from .policy_receipts import DispatchReceipt


class CooperativePlay:
    """Yield overlaps for their original pulse. Never queue or replay a contested press."""

    def __init__(self, inputs, controls=()):
        if inputs.player is None:
            raise ComputerUseError('Cooperative play requires a verified physical control monitor.')
        self.player = inputs.player
        self.timeline = inputs.player_trace = PlayerTimeline(controls)
        self.actor = ActorTimeline()
        self.last_cutoff = self.last_actor_cutoff = -1
        self.revision = 0
        self.generation = -1
        self.receipt: DispatchReceipt | None = None
        self.skipped = set()
        self._skipped_reasons: dict[str, str] = {}
        self.yields = Counter()
        self.withheld = deque(maxlen=256)
        self.withheld_lost_ms = -1
        self.transfers = Counter()
        self.mixed = False
        self.assisted_views = 0

    @staticmethod
    def _physical_key(key: str) -> str:
        return {'ctrl': 'ctrl_l', 'shift': 'shift_l'}.get(key, key)

    def owned_physical(self, key: str, held: frozenset[str]) -> str | None:
        physical = self._physical_key(key)
        return physical if physical in held else None

    def player_owns(self, key):
        _, held = self.player.shared_state()
        return self.owned_physical(key, held) is not None

    def transfer(self, key, ms):
        self.actor.record(ms, key, False, transferred=True)
        self.transfers[key] += 1
        self.mixed = True

    def occupied(self, key, ms, reason):
        if key not in self.skipped:
            self.yields[key] += 1
            if self.receipt is not None:
                self.receipt.withheld[key] += 1
            if len(self.withheld) == self.withheld.maxlen:
                self.withheld_lost_ms = self.withheld[0][0]
            self.withheld.append((ms, key, reason))
            self.skipped.add(key)
            self._skipped_reasons[key] = reason
        self.mixed = True

    def skip_reason(self, key: str) -> str | None:
        """Return the active withhold reason for a currently skipped control, or None."""
        return self._skipped_reasons.get(key)

    def filter(self, generation, wanted, directions, ms, *,
               transferred_held: frozenset[str] = frozenset(),
               resolve_wanted=None):
        _, live_held = self.player.shared_state()
        if resolve_wanted is not None:
            wanted, late_transferred = resolve_wanted(live_held)
            if late_transferred:
                transferred_held = transferred_held | late_transferred
        if self.generation != generation:
            self.skipped.clear()
            self._skipped_reasons.clear()
            self.generation = generation
        self.skipped.intersection_update(wanted)
        if self._skipped_reasons:
            for key in tuple(self._skipped_reasons):
                if key not in self.skipped:
                    del self._skipped_reasons[key]
        held = live_held | transferred_held if transferred_held else live_held
        if held:
            self.mixed = True
            busy = set(held)
            for modifier in ('shift', 'ctrl'):
                if f'{modifier}_l' in held or f'{modifier}_r' in held:
                    busy.add(modifier)
            for a, b in directions.opposing:
                if a in held:
                    busy.add(b)
                if b in held:
                    busy.add(a)
            for key in wanted:
                if key in busy:
                    self.occupied(key, ms, 'player_overlap' if key in held else 'conflicting_control')
        return [key for key in wanted if key not in self.skipped]

    def take(self):
        revision, held = self.player.shared_state()
        mixed = self.mixed or bool(held) or revision != self.revision
        self.revision, self.mixed = revision, False
        self.assisted_views += int(mixed)
        return mixed

    def review(self, frame_ms):
        mixed = self.take()
        actions, through = self.timeline.read(self.last_cutoff+1, frame_ms, limit=96)
        self.last_cutoff = max(self.last_cutoff, through)
        start = self.last_actor_cutoff+1
        dispatched = self.actor.at_frame(start, frame_ms)
        self.last_actor_cutoff = max(self.last_actor_cutoff, frame_ms)
        withheld = [entry for entry in self.withheld if start <= entry[0] <= frame_ms]
        state = dict(player_assisted=mixed or bool(actions) or bool(withheld))
        if withheld or self.withheld_lost_ms >= start:
            state['withheld'] = dict(columns=['at_ms', 'control', 'reason'], events=withheld,
                                     incomplete=self.withheld_lost_ms >= start)
        if actions:
            state['player_actions'] = actions
        if (self.receipt and self.receipt.activated_ms is not None and self.receipt.capture_ms is not None
                and start <= self.receipt.activated_ms <= frame_ms):
            state['policy_activation'] = self.receipt.activation_context(actions)
        if dispatched:
            state['actor_actions'] = compact_actions(dispatched)
        return state

    def align(self, state, frame_ms, movement):
        """Separate state at dispatch time from causes of a previously captured image."""
        state.update(self.review(frame_ms))
        actor = state.get('actor_actions')
        if actor and actor['incomplete']:
            # Do not infer a solo player demonstration from an incomplete actor journal.
            state['player_assisted'] = True
        actions = actor['actions'] if actor else []
        keys = {item[0] for item in actions}
        counts = (0, 0)
        if actor and 'relative_counts' in actor:
            keys.add('move_relative')
            counts = tuple(actor['relative_counts'])
        state['dispatched'] = sorted(keys)
        state['relative_counts'] = counts
        state.pop('movement_ms', None)
        spans = [(key, at, duration) for key, at, duration, _, _ in actions if key in movement]
        if spans:
            origin = spans[0][1]
            state['movement_ms'] = [(key, at-origin, duration) for key, at, duration in spans]

    def report(self):
        return dict(yielded=dict(self.yields), transferred=dict(self.transfers),
                    assisted_views=self.assisted_views)
