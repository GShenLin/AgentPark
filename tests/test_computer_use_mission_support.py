"""Check durable location evidence and non-blocking public guide selection without a live desktop."""
import json
from threading import Event
from types import SimpleNamespace as NS

import pytest

from src.computer_use.fast_actor.advisory import ParallelAdvisor
from src.computer_use.fast_actor.contracts import FastActorConfig
from src.computer_use.fast_actor.learning.archive import Archive
from src.computer_use.fast_actor.learning.bindings import ControlMemory
from src.computer_use.fast_actor.learning.contracts import LearningOptions
from src.computer_use.fast_actor.learning.mission_evidence import Landmark, MissionEvidence, TrackedObjective
from src.computer_use.fast_actor.learning.navigation import Navigator, ResearchCourse
from src.computer_use.fast_actor.learning.strategy import Strategy
from src.computer_use.fast_actor.progress import ProgressLedger
from tests.test_computer_use_mission_planning import Planner, campaign, wait_for_reply


def marker(name):
    return Landmark(kind='checkpoint', name=name, indicator='local rest menu caption')


def sight(view):
    return dict(after=view, effect='maintenance', place='window', credited=False, evidence='caption shown')


def test_observed_locations_do_not_advance_the_objective_or_repeat_and_reload_as_historical(tmp_path):
    objective = TrackedObjective(title='quest', step='reach the summit', marker='tracked')
    evidence = MissionEvidence(objective)
    evidence.record(sight(1), None, marker('bay'))
    first = evidence.snapshot().revision
    evidence.record(sight(2), None, marker('bay'))
    assert evidence.snapshot().revision == first
    evidence.record(sight(3), None, marker('hut'))
    evidence.record(sight(4), None)
    facts = evidence.snapshot()
    assert facts.target == objective and facts.marker_context()['earlier'] == ['bay']
    assert facts.marker_context()['latest']['name'] == 'hut'
    assert facts.marker_context()['observed_at'] == 3 and not any(r['credited'] for r in facts.outcomes)
    strategy = Strategy()
    strategy.markers, strategy.tracked = facts.markers, facts.target
    archive = Archive(tmp_path/'bindings', 'app')
    archive.save(strategy)
    restored = Strategy()
    archive.restore(restored)
    history = MissionEvidence(restored.tracked, restored.markers).snapshot()
    assert history.marker_context()['historical'] and history.marker_context()['observed_at'] is None
    assert history.marker_context()['latest']['name'] == 'hut'


def request_choice(client, number):
    def answer(name, schema, *args, **kwargs):
        assert name == 'plan_course' and schema is ResearchCourse
        client.requests.append(json.loads(kwargs['prompt_text']))
        return ResearchCourse(status='uncertain', objective='find entry', evidence='blocked', verify='door',
                              public_question=number)
    client.structured_review = answer


def test_active_planner_reuses_all_mission_references_and_can_request_only_known_public_text():
    obj = campaign()
    obj.options = LearningOptions(rounds=4, public_questions=['public routes', 'public hazards'])
    obj.config = FastActorConfig(max_steps=45)
    obj.strategy = Strategy()
    for topic in ('historic trail', 'controls', 'public routes'):
        obj.strategy.answers[topic] = dict(note=topic+' notes', sources=[dict(title='A', url='https://example.org')])
    obj.scene = NS(controls=frozenset(['r']))
    obj.bindings = ControlMemory('isolated', None)
    obj.cancel.check = lambda: None
    obj.query = None
    obj.run.goal = 'private destination'
    client = Planner()
    request_choice(client, 1)
    obj.run.advisor = ParallelAdvisor(Planner(), share_image=True, progress=ProgressLedger(None))
    entered, release = Event(), Event()
    sent = []

    def search(*, query, cancel):
        sent.append(query)
        entered.set()
        assert release.wait(3)
        return dict(note='landmark', sources=[dict(title='A', url='https://example.org')])

    actor = NS()
    obj.prepare(actor, lambda: client, search)
    nav = actor.attempt.navigator
    assert nav.consult(1, [], ['private trace']) is None
    wait_for_reply(nav)
    try:
        assert client.requests[0]['public_questions'] == {'1': 'public hazards'}
        assert len(client.requests[0]['public_notes']) == 3
        assert nav.consult(2, [], [])['research_started']
        assert entered.wait(1) and sent == ['public hazards']
        assert obj.query == 'public hazards' and not nav.questions
        assert nav.consult(3, [], []) is None
        assert not obj.run.advisor.planning_references()
    finally:
        release.set()
        nav.close()
        obj.run.advisor.close()


@pytest.mark.parametrize('reason', ['superseded', 'unknown', 'cancelled'])
def test_no_lookup_from_invalid_or_retired_plans(reason):
    client = Planner()
    sent = []
    request_choice(client, 99 if reason == 'unknown' else 0)
    nav = Navigator(lambda: client, Event(), 'goal', Strategy(), questions=['public'], research=sent.append)
    evidence = MissionEvidence(None)
    nav.consult(1, [], [], facts=evidence.snapshot())
    wait_for_reply(nav)
    if reason == 'superseded':
        evidence.record(sight(2), None, marker('new'))
    if reason == 'cancelled':
        nav.close()
    assert nav.consult(2, [], [], facts=evidence.snapshot()) is None
    assert sent == []
    events = nav.close()
    assert events[0]['state'] == {'superseded': 'superseded', 'unknown': 'failed',
                                  'cancelled': 'undelivered'}[reason]
