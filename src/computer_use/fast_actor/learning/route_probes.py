"""Bound a planner's navigation questions to the observations available after delivery."""
from __future__ import annotations

from collections import deque
from typing import Literal

from pydantic import Field

from ...realtime.policy import Contract


class InvalidCheck(ValueError):
    """The judgment may be retried on new evidence. Never deliver or apply this proposal."""


class Assessment(Contract):
    outcome: Literal['supported', 'contradicted', 'inconclusive', 'untested']
    view: int | None = Field(ge=1, description='Index from probe_results, null if no applicable result.')
    reason: str = Field(min_length=1, max_length=110, description='Specific evidence or reason for uncertainty.')


CHECK = (
    ' First assess open_probe using only probe_results from AFTER its delivery. This applies to '
    'an apparently confident recommendation too. Check the actual approach attempted. A failed '
    'attempt can contradict that maneuver without ruling out every approach. An older passage, '
    'an intended action or a change of camera alone cannot establish that a route is passable. '
    'Cite the index of a listed follow-up observation for supported or contradicted. Use untested '
    'with null if no attempt is apparent, inconclusive if the visible result cannot decide it. '
    'If still relevant and untested, retain a useful discriminator instead of drifting between '
    'hypotheses. If displaced, explain why. Reconcile contradictory route_checks. '
    'When the same attempted passage failed more than once, identify what differed between tries '
    'and propose a distinct test, including backtracking to a verified fork if appropriate. '
    'These assessments are working hypotheses, never completion or progress credit.'
)


class RouteProbes:
    """Owned by the planner coordinator. Worker payloads have immutable snapshots of the evidence."""

    def __init__(self):
        self.current = None
        self.recent: deque[dict] = deque(maxlen=4)

    def reset(self):
        self.current = None
        self.recent.clear()

    def supply(self, payload, facts):
        if self.current and facts is not None:
            payload['open_probe'] = self.current
            payload['probe_results'] = [o for o in facts.outcomes
                                        if o['index'] > self.current['delivered']]
        if self.recent:
            payload['route_checks'] = list(self.recent)

    @staticmethod
    def assess(payload, answer: Assessment) -> dict:
        results = {r['index']: r for r in payload['probe_results']}
        found = results.get(answer.view)
        if answer.view is not None and not found:
            raise InvalidCheck('Route check cited an unknown or pre-delivery view.')
        if answer.outcome == 'untested' and answer.view is not None:
            raise InvalidCheck('An untested route cannot cite a test result.')
        if answer.outcome in ('supported', 'contradicted'):
            if not found or not found['evidence'].strip() or found['effect'] == 'uncertain':
                raise InvalidCheck('A decisive route check requires a follow-up observation.')
        probe = payload['open_probe']
        result = dict(source=probe['source'], question=probe['question'], **answer.model_dump())
        if found:
            result.update(evidence=found['evidence'], effect=found['effect'],
                          attribution=found.get('attribution', 'unknown'))
        return result

    def delivered(self, event):
        if 'previous_probe' in event:
            self.recent.append(event['previous_probe'])
        self.current = None
        course = event['course']
        if course['objective'].strip() and course['verify'].strip():
            self.current = dict(source=event['source'], delivered=event['decision'],
                                status=course['status'], question=course['objective'], verify=course['verify'])
