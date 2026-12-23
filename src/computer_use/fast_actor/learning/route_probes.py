"""Bound a planner's navigation questions to the observations available after delivery."""
from __future__ import annotations

from collections import deque
from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Literal

from pydantic import Field

from ...realtime.policy import Contract


class InvalidCheck(ValueError):
    """The judgment may be retried on new evidence. Never deliver or apply this proposal."""


VALID_OBSERVATION_EFFECTS = frozenset({
    'crossed', 'objective_changed', 'verified_action', 'view_only',
    'maintenance', 'unchanged', 'obstructed', 'uncertain',
})
DECISIVE_OBSERVATION_EFFECTS = VALID_OBSERVATION_EFFECTS - {'uncertain'}


class Assessment(Contract):
    outcome: Literal['supported', 'contradicted', 'inconclusive', 'untested']
    view: int | None = Field(ge=1, description='Index from probe_results, null if no applicable result.')
    reason: str = Field(min_length=1, max_length=110, description='Specific evidence or reason for uncertainty.')


@dataclass(frozen=True)
class ProbeEvidence:
    """Immutable per-request view index sets and observation facts for one open_probe."""
    source: int
    question: str
    delivered: int
    all_views: tuple[int, ...]
    decisive_views: tuple[int, ...]
    results: Mapping[int, Mapping[str, Any]]
    invalid_views: Mapping[int, str]


def _is_decisive_observation(entry: Mapping[str, Any]) -> bool:
    effect = entry.get('effect')
    evidence = entry.get('evidence')
    return (isinstance(effect, str) and effect in DECISIVE_OBSERVATION_EFFECTS
            and isinstance(evidence, str) and bool(evidence.strip()))


def extract_probe_evidence(payload: Mapping[str, Any]) -> ProbeEvidence:
    """Bind allowed view IDs and observation records to an immutable snapshot of one payload."""
    probe = payload.get('open_probe')
    if not isinstance(probe, Mapping):
        raise InvalidCheck('Open probe metadata is missing or invalid.')
    source = probe.get('source')
    delivered = probe.get('delivered')
    question = probe.get('question')
    if type(source) is not int or source < 1:
        raise InvalidCheck('Open probe requires a valid source view index.')
    if type(delivered) is not int or delivered < source:
        raise InvalidCheck('Open probe requires a valid delivery view index.')
    if not isinstance(question, str) or not question.strip():
        raise InvalidCheck('Open probe requires a non-empty question.')
    raw_results = payload.get('probe_results')
    if not isinstance(raw_results, (list, tuple)):
        raise InvalidCheck('Open probe requires a list of follow-up observations.')

    results: dict[int, Mapping[str, Any]] = {}
    invalid_views: dict[int, str] = {}
    seen_post_delivery: set[int] = set()
    for raw in raw_results:
        if not isinstance(raw, Mapping):
            continue
        idx = raw.get('index')
        if type(idx) is not int or idx <= delivered:
            continue
        if idx in seen_post_delivery:
            results.pop(idx, None)
            invalid_views[idx] = 'Route check view has duplicate observations.'
            continue
        seen_post_delivery.add(idx)
        effect = raw.get('effect')
        if not isinstance(effect, str) or effect not in VALID_OBSERVATION_EFFECTS:
            invalid_views[idx] = 'Route check view has an invalid or missing observation effect.'
            continue
        evidence_text = raw.get('evidence')
        if not isinstance(evidence_text, str):
            invalid_views[idx] = 'Route check view has invalid or missing observation evidence.'
            continue
        results[idx] = MappingProxyType(deepcopy(dict(raw)))

    ordered = tuple(sorted(results))
    decisive = tuple(idx for idx in ordered if _is_decisive_observation(results[idx]))
    return ProbeEvidence(
        source=source,
        question=question,
        delivered=delivered,
        all_views=ordered,
        decisive_views=decisive,
        results=MappingProxyType(results),
        invalid_views=MappingProxyType(invalid_views),
    )


def _assessment_branch(
    *,
    outcomes: list[str],
    outcome_desc: str,
    view_schema: dict[str, Any],
    reason_schema: dict[str, Any],
) -> dict[str, Any]:
    return {
        'type': 'object',
        'additionalProperties': False,
        'properties': {
            'outcome': {
                'type': 'string',
                'enum': outcomes,
                'description': outcome_desc,
            },
            'view': view_schema,
            'reason': deepcopy(reason_schema),
        },
        'required': ['outcome', 'view', 'reason'],
    }


def constrain_assessment_schema(schema: dict[str, Any], evidence: ProbeEvidence) -> None:
    """Constrain check ($defs.Assessment) to the valid (outcome, view) combinations for this payload."""
    definitions = schema.get('$defs')
    if not isinstance(definitions, dict) or not isinstance(definitions.get('Assessment'), dict):
        raise ValueError('Checked course schema is missing $defs.Assessment.')
    assessment_def = definitions['Assessment']
    props = assessment_def.get('properties')
    if not isinstance(props, dict) or not isinstance(props.get('reason'), dict):
        raise ValueError('Checked course Assessment schema is missing reason property.')
    reason_schema = deepcopy(props['reason'])
    reason_schema.pop('default', None)

    if not evidence.all_views:
        definitions['Assessment'] = _assessment_branch(
            outcomes=['inconclusive', 'untested'],
            outcome_desc='No valid post-delivery probe_results exist yet; use untested or inconclusive.',
            view_schema={
                'type': 'null',
                'description': 'Must be null because probe_results has no valid post-delivery observations.',
            },
            reason_schema=reason_schema,
        )
        return

    all_list = list(evidence.all_views)
    branches: list[dict[str, Any]] = []
    if evidence.decisive_views:
        decisive_list = list(evidence.decisive_views)
        branches.append(_assessment_branch(
            outcomes=['supported', 'contradicted'],
            outcome_desc='Decisive outcome grounded in a listed decisive post-delivery observation.',
            view_schema={
                'type': 'integer',
                'enum': decisive_list,
                'description': f'Allowed decisive post-delivery probe_results view index: {decisive_list}.',
            },
            reason_schema=reason_schema,
        ))
    branches.append(_assessment_branch(
        outcomes=['inconclusive'],
        outcome_desc='Inconclusive outcome when visible follow-up results cannot decide the open probe.',
        view_schema={
            'anyOf': [
                {'type': 'integer', 'enum': all_list},
                {'type': 'null'},
            ],
            'description': f'Allowed post-delivery probe_results view index: {all_list}, or null.',
        },
        reason_schema=reason_schema,
    ))
    branches.append(_assessment_branch(
        outcomes=['untested'],
        outcome_desc='Untested outcome when no post-delivery attempt is apparent.',
        view_schema={
            'type': 'null',
            'description': 'Must be null when outcome is untested.',
        },
        reason_schema=reason_schema,
    ))
    definitions['Assessment'] = {'anyOf': branches}


CHECK = (
    ' First assess open_probe using only probe_results from AFTER its delivery. This applies to '
    'an apparently confident recommendation too. Check the actual approach attempted. A failed '
    'attempt can contradict that maneuver without ruling out every approach. An older passage, '
    'an intended action or a change of camera alone cannot establish that a route is passable. '
    'Cite the index of a non-uncertain probe_results observation with concrete evidence for supported '
    'or contradicted; never cite actual_outcomes or pre-delivery views. Use untested with null if no '
    'attempt is apparent, inconclusive (citing a probe_results index or null) if the visible result '
    'cannot decide it. '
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
            delivered = self.current['delivered']
            payload['open_probe'] = dict(self.current)
            payload['probe_results'] = [deepcopy(o) for o in facts.outcomes
                                        if type(o.get('index')) is int and o['index'] > delivered]
        if self.recent:
            payload['route_checks'] = [deepcopy(r) for r in self.recent]

    @staticmethod
    def assess_evidence(evidence: ProbeEvidence, answer: Assessment) -> dict:
        if answer.view is not None and answer.view in evidence.invalid_views:
            raise InvalidCheck(evidence.invalid_views[answer.view])
        found = evidence.results.get(answer.view)
        if answer.view is not None and not found:
            raise InvalidCheck('Route check cited an unknown or pre-delivery view.')
        if answer.outcome == 'untested' and answer.view is not None:
            raise InvalidCheck('An untested route cannot cite a test result.')
        if answer.outcome in ('supported', 'contradicted'):
            if not found or answer.view not in evidence.decisive_views:
                raise InvalidCheck('A decisive route check requires a follow-up observation.')
        result = dict(source=evidence.source, question=evidence.question, **answer.model_dump())
        if found:
            result.update(evidence=found['evidence'], effect=found['effect'],
                          attribution=found.get('attribution', 'unknown'))
        return result

    @staticmethod
    def assess(payload: Mapping[str, Any] | ProbeEvidence, answer: Assessment) -> dict:
        evidence = payload if isinstance(payload, ProbeEvidence) else extract_probe_evidence(payload)
        return RouteProbes.assess_evidence(evidence, answer)

    def delivered(self, event):
        if 'previous_probe' in event:
            self.recent.append(dict(event['previous_probe']))
        self.current = None
        course = event['course']
        if course['objective'].strip() and course['verify'].strip():
            self.current = dict(source=event['source'], delivered=event['decision'],
                                status=course['status'], question=course['objective'], verify=course['verify'])
