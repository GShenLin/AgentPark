"""Chronological travel evidence including revisits, kept separate from progress credit."""
from __future__ import annotations

from collections import deque


class PassageHistory:
    """Record observed crossings in order. Graph identities are hypotheses of the verifier."""

    def __init__(self):
        self.arrivals = deque(maxlen=16)

    def observe(self, event):
        if not event.get('observed_passage'):
            return
        arrival = dict(view=event['after'], node=event['to_node'], place=event['place'],
                       evidence=event['evidence'], attribution=event.get('attribution', 'agent'),
                       credited=event['credited'])
        previous = next((step for step in reversed(self.arrivals) if step['node'] == arrival['node']), None)
        if previous:
            arrival['previous_arrival'] = previous['view']
        self.arrivals.append(arrival)

    def context(self):
        if not self.arrivals:
            return None
        ordered = list(self.arrivals)
        # Keep record order. An unobserved detour between two verified arrivals is possible.
        result = dict(arrivals=ordered[-8:])
        repeated = next((step for step in reversed(ordered) if 'previous_arrival' in step), None)
        if repeated:
            start, end = repeated['previous_arrival'], repeated['view']
            between = [step for step in ordered if start <= step['view'] <= end]
            if between and between[0]['view'] == start:
                result['return_segment'] = [dict(view=i['view'], node=i['node'], place=i['place']) for i in between]
        return result
