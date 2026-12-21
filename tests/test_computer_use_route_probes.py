"""Navigation questions persist as hypotheses and must cite post-delivery checks."""
import json
from threading import Event

import pytest

from src.computer_use.fast_actor.learning.mission_evidence import MissionEvidence, TrackedObjective
from src.computer_use.fast_actor.learning.navigation import CheckedCourse, CheckedResearchCourse, Navigator
from src.computer_use.fast_actor.learning.route_probes import Assessment, InvalidCheck, RouteProbes
from src.computer_use.fast_actor.learning.strategy import Strategy
from tests.test_computer_use_mission_planning import Planner, wait_for_reply


def event(index, **data):
    return dict(dict(after=index, effect='obstructed', credited=False, place='arch',
                     evidence='fixed bars block the opening', controls=['forward']), **data)


def test_open_question_retained_for_followup_never_becomes_a_confirmed_route():
    facts = MissionEvidence(None)
    facts.record(event(2), None)
    client = Planner()
    calls = []
    def answer(name, schema, *args, **kw):
        body = json.loads(kw['prompt_text'])
        calls.append(body)
        if len(calls) == 1:
            return schema(status='uncertain', objective='Can one cross the arch?', verify='see beyond bars',
                          evidence='arch')
        if len(calls) == 2:
            assert schema is CheckedCourse
            return schema(status='reorient', objective='inspect alternative', verify='another opening',
                           evidence='fixed bars', check=dict(outcome='contradicted', view=3, reason='bars'))
        assert schema is CheckedCourse
        return schema(status='on_course', objective='inspect side passage', verify='see terraces', evidence='gap',
                      check=dict(outcome='untested', view=None, reason='no new readings'))
    client.structured_review = answer
    nav = Navigator(lambda: client, Event(), 'mission', Strategy())
    def consult(i):
        return nav.consult(i, [], [], facts=facts.snapshot())
    try:
        consult(1)
        wait_for_reply(nav)
        assert consult(2)['state'] == 'probe_delivered'
        assert not nav.stage and nav.probes.current['delivered'] == 2
        facts.record(event(3, player_assisted=True, attribution='mixed', limitation='locked from inside'), None)
        assert consult(3) is None
        consult(4)
        wait_for_reply(nav)
        next_ = consult(5)
        assert next_['previous_probe']['source'] == 1
        assert next_['previous_probe']['attribution'] == 'mixed'
        assert nav.stage['course']['objective'] == 'inspect alternative'
        assert nav.probes.current['source'] == 4 and nav.probes.current['status'] == 'reorient'
        assert calls[1]['open_probe']['question'] == 'Can one cross the arch?'
        assert [v['index'] for v in calls[1]['probe_results']] == [3]
        assert calls[1]['probe_results'][0]['limitation'] == 'locked from inside'
        assert calls[1]['probe_results'][0]['actor_controls'] == ['forward']
        consult(7)
        wait_for_reply(nav)
        assert calls[-1]['route_checks'][0]['outcome'] == 'contradicted'
        assert calls[-1]['open_probe']['question'] == 'inspect alternative'
        assert calls[-1]['probe_results'] == []
        facts.record(event(8), TrackedObjective(title='new', step='find flag', marker='check'))
        consult(8)
        assert not nav.probes.recent
    finally:
        nav.close()


def test_unverified_result_cannot_trigger_research_or_retire_the_open_question():
    facts = MissionEvidence(None)
    sent = []
    client = Planner()
    def answer(name, schema, *args, **kw):
        if schema is CheckedResearchCourse:
            return schema(status='next_stage', objective='enter', evidence='earlier', verify='trees',
                          public_question=0, check=dict(outcome='supported', view=2, reason='old statement'))
        return schema(status='uncertain', objective='gate?', evidence='old', verify='trees', public_question=None)
    client.structured_review = answer
    nav = Navigator(lambda: client, Event(), 'goal', Strategy(), questions=['guide'], research=sent.append)
    facts.record(event(2), None)
    for i in (1, 2, 4, 5):
        nav.consult(i, [], [], facts=facts.snapshot())
        wait_for_reply(nav)
    assert not sent and nav.probes.current and nav.probes.current['source'] == 1
    last = nav.close()[-1]
    assert last['state'] == 'failed' and last['retryable'] and 'pre-delivery' in last['error']


@pytest.mark.parametrize('outcome,view', [('supported', None), ('contradicted', 7), ('untested', 7),
                                         ('inconclusive', 4)])
def test_inconclusive_views_do_not_support_decisive_conclusions(outcome, view):
    data = dict(probe_results=[dict(index=7, effect='uncertain', evidence='unclear')],
                open_probe=dict(source=2, question='route?'))
    with pytest.raises(InvalidCheck):
        RouteProbes.assess(data, Assessment(outcome=outcome, view=view, reason='test'))
    assert RouteProbes.assess(data, Assessment(outcome='inconclusive', view=7,
                                               reason='occlusion'))['evidence'] == 'unclear'
