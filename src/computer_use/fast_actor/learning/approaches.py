"""What both participants did on the approach to a verified crossing. No executable input."""
from __future__ import annotations

from collections import Counter, deque
from dataclasses import dataclass


@dataclass(frozen=True)
class Step:
    view: int
    actor: tuple[str, ...]
    player: tuple[tuple[str, int], ...]
    continued: tuple[str, ...]
    pointer: bool
    incomplete: bool

    def describe(self):
        item = dict(view=self.view, actor=self.actor, player_presses=dict(self.player))
        if self.continued:
            item['already_held'] = self.continued
        if self.pointer:
            item['player_turned_or_moved_pointer'] = True
        if self.incomplete:
            item['partial'] = True
        return item


class Approaches:
    """Pending visual reviews may skip a turn. Retain inputs before queuing and cut by source index."""

    def __init__(self):
        self.recent: deque[Step] = deque(maxlen=16)
        self.confirmed: deque[dict] = deque(maxlen=4)
        self.boundary = 0

    def observe(self, index, controls, player_actions, *, assisted):
        if self.recent and index <= self.recent[-1].view:
            raise ValueError('Approach observations must be in increasing visual order.')
        player = player_actions['actions'] if player_actions else ()
        presses = Counter(a['control'] for a in player if not a['continued'])
        carried = tuple(dict.fromkeys(a['control'] for a in player if a['continued']))
        pointer = bool(player_actions and player_actions.get('pointer_motion_ms'))
        incomplete = bool(player_actions['incomplete'] if player_actions else assisted)
        self.recent.append(Step(index, tuple(controls), tuple(presses.items()), carried, pointer, incomplete))

    def change_objective(self, index):
        self.boundary = index
        self.confirmed.clear()

    def record(self, event: dict):
        if not (event.get('credited') or event.get('observed_passage')) or not event.get('live'):
            return
        index = event['after']
        if event['effect'] != 'crossed':
            if event['effect'] == 'objective_changed':
                self.change_objective(index)
            return
        path = [step for step in self.recent if self.boundary < step.view <= index][-5:]
        self.boundary = index
        if not path or path[-1].view != index or not any(s.player or s.continued or s.pointer for s in path):
            return
        self.confirmed.append(dict(arrival=index, place=event['place'], visible=event['evidence'],
                                   last_interval=event.get('attribution', 'agent'),
                                   preceding_observations=[s.describe() for s in path]))
