"""Per-policy dispatch evidence. The short raw edge ring may roll over many times during play."""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field


@dataclass
class DispatchReceipt:
    generation: int
    capture_ms: int | None
    activated_ms: int | None = None
    inherited: tuple[str, ...] = ()
    first_edge_ms: int | None = None
    first_press_ms: dict[str, int] = field(default_factory=dict)
    presses: Counter = field(default_factory=Counter)
    withheld: Counter = field(default_factory=Counter)
    transferred: Counter = field(default_factory=Counter)
    pointer_events: int = 0

    def activate(self, ms, held):
        if self.activated_ms is not None:
            raise ValueError('A published drive cannot become active twice.')
        if self.capture_ms is not None and ms < self.capture_ms:
            raise ValueError('Policy activation predates its observation.')
        self.activated_ms = ms
        self.inherited = tuple(sorted(held))

    def record(self, ms, key, down, dx, dy, transferred):
        if transferred:
            self.transferred[key] += 1
            return
        if not (down or dx or dy):
            return
        if self.first_edge_ms is None:
            self.first_edge_ms = ms
        if down:
            self.first_press_ms.setdefault(key, ms)
            self.presses[key] += 1
        if dx or dy:
            self.pointer_events += 1

    def activation_context(self, player_actions):
        if self.capture_ms is None or self.activated_ms is None:
            return None
        status = dict(policy=self.generation, source_view_ms=self.capture_ms, activated_ms=self.activated_ms)
        if self.inherited:
            status['already_held_by_actor'] = self.inherited
        if player_actions:
            start, end = self.capture_ms, self.activated_ms
            presses = Counter(e['control'] for e in player_actions['actions']
                              if not e['continued'] and start < e['at_ms'] < end)
            status['player_presses_before_activation'] = dict(presses)
            status['partial'] = (player_actions['incomplete'] or player_actions['from_ms'] > start+1
                                 or player_actions['through_ms'] < end)
        return status

    def report(self):
        controls = set(self.presses)
        if self.pointer_events:
            controls.add('move_relative')
        return dict(observed_controls=sorted(controls), first_edge_ms=self.first_edge_ms,
                    dispatch=dict(observed_ms=self.capture_ms, activated_ms=self.activated_ms,
                                  inherited=self.inherited, presses=dict(self.presses),
                                  first_press_ms=dict(self.first_press_ms), pointer_events=self.pointer_events,
                                  withheld=dict(self.withheld), transferred=dict(self.transferred)))
