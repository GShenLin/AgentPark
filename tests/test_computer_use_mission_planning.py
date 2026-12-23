"""Test the mission loop without an actual device or hosted model."""
import json
from contextlib import nullcontext
from threading import Event
from time import monotonic, perf_counter, sleep
from types import SimpleNamespace as NS

import pytest

from src.computer_use.fast_actor.advisory import ParallelAdvisor
from src.computer_use.fast_actor.contracts import FastActorConfig
from src.computer_use.fast_actor.learning.archive import Archive
from src.computer_use.fast_actor.learning.bindings import ControlMemory
from src.computer_use.fast_actor.learning.campaign import Campaign
from src.computer_use.fast_actor.learning.contracts import LearningOptions
from src.computer_use.fast_actor.learning.mission_evidence import MissionEvidence, TrackedObjective
from src.computer_use.fast_actor.learning.navigation import Course, Navigator
from src.computer_use.fast_actor.learning.strategy import Strategy
from src.computer_use.fast_actor.progress import ProgressLedger


def campaign():
    obj = Campaign.__new__(Campaign)
    obj.config = NS(max_steps=30)
    obj.archive = None
    obj.calls = 9
    obj.options = LearningOptions(rounds=5)
    obj.cancel = NS(is_set=lambda: False)
    obj.run = NS(steering=NS(revision=2), token=NS(reason=None), teaching=NS(since=lambda _: ()))
    obj.steering = 2
    obj.teaching_cursor = 0
    obj.stop = None
    obj.rounds = [dict(status='stalled', review=dict(source='A', debrief=dict(change='old path'))),
                  dict(status='stalled')]
    return obj


def assessment():
    return dict(id=4, source='B', status='reviewed', debrief=dict(change='check different exit', resume=True),
                renewal=dict(basis='new_branch', difference='previous exit blocked', replaces=3))


def test_two_stalls_require_a_distinct_reviewed_alternative():
    obj, result = campaign(), NS(status='stalled')
    assert obj._can_continue(result, assessment()) is None
    for patch in [dict(difference='  '), dict(replaces=1), dict(basis='unchanged')]:
        review = assessment()
        review['renewal'].update(patch)
        assert obj._can_continue(result, review)
    review = assessment()
    review['source'] = 'A'
    assert obj._can_continue(result, review) == 'duplicate_evidence'
    review = assessment()
    review['debrief']['change'] = 'old path'
    assert obj._can_continue(result, review) == 'repeated_experiment'


@pytest.mark.parametrize('condition,stop', [
    ('calls', 'decision_budget'), ('cancel', 'cancelled'), ('steered', 'steered'),
    ('rounds', 'round_budget'), ('goal', 'goal_reported'), ('blocked', 'blocked')])
def test_recovery_never_overrides_the_mission_envelope(condition, stop):
    obj, result = campaign(), NS(status='stalled', turn_timings=[])
    if condition == 'calls':
        obj.calls = 30
    elif condition == 'cancel':
        obj.cancel.is_set = lambda: True
    elif condition == 'steered':
        obj.run.steering.revision += 1
    elif condition == 'rounds':
        obj.rounds += [dict(status='stalled')]*3
    elif condition == 'goal':
        result.status = 'completed'
    elif condition == 'blocked':
        result.status = 'blocked'
    assert obj._can_continue(result, assessment()) == stop


def test_only_verified_crossing_names_survive_a_profile_reload(tmp_path):
    s = Strategy()
    archive = Archive(tmp_path/'bindings', 'app')
    s.remember(dict(history=[dict(credited=True, place='old arch', effect='crossed', milestone='arrived'),
                             dict(credited=False, place='guess', effect='crossed', milestone='')]))
    archive.save(s)
    new = Strategy()
    archive.restore(new)
    assert list(new.places) == ['old arch']
    ledger = ProgressLedger(30, prior_landmarks=('old town',), return_landmark='old town')
    ledger.include_landmarks(new.places)
    assert ledger.prior == {'old town': -1, 'old arch': -2} and ledger.return_id == -1
    assert new.journeys[0].path[0].milestone == 'arrived'
    foreign = Strategy()
    Archive(tmp_path/'bindings', 'other_app').restore(foreign)
    assert not foreign.places


class Planner:
    def __init__(self):
        self.started, self.finish, self.closed = Event(), Event(), Event()
        self.requests = []

    def structured_review(self, name, schema, *args, **kwargs):
        assert name == 'plan_course' and schema is Course
        self.requests.append(kwargs)
        self.started.set()
        self.finish.wait(2)
        return Course(status='next_stage', objective='find steps', verify='floor change', evidence='open door')

    def close(self):
        self.closed.set()


def wait_for_reply(planner):
    until = monotonic()+2
    while monotonic() < until:
        with planner.lock:
            if not planner.active:
                return
        sleep(.005)
    pytest.fail('planner did not stop')


def test_planner_does_not_block_steps_and_never_issues_actions():
    client = Planner()
    planner = Navigator(lambda: client, Event(), 'goal', Strategy())
    assert planner.consult(1, [], []) is None and client.started.wait(1)
    assert planner.consult(2, [], []) is None and len(client.requests) == 1
    client.finish.set()
    wait_for_reply(planner)
    update = planner.consult(3, [], [])
    assert update['decision'] == 3 and update['source'] == 1
    assert set(update['course']) == {'evidence', 'objective', 'verify', 'status'}
    assert planner.close()[0]['state'] == 'delivered'
    assert client.closed.is_set()


def test_late_answer_cannot_escape_its_attempt():
    client = Planner()
    planner = Navigator(lambda: client, Event(), 'goal', Strategy())
    planner.consult(1, [], [])
    assert client.started.wait(1)
    events = planner.close()
    client.finish.set()
    assert client.closed.wait(1)
    assert planner.consult(2, [], []) is None
    assert events == [dict(source=1, state='cancelled')]
    assert client.requests[0]['cancel'].is_set()


def test_task_display_survives_views_and_invalidates_a_late_route_without_interrupting_play(tmp_path):
    strategy = Strategy()
    evidence = MissionEvidence(None)
    client = Planner()
    nav = Navigator(lambda: client, Event(), 'goal', strategy)
    assert nav.consult(1, [], [], facts=evidence.snapshot()) is None
    assert client.started.wait(1)
    target = TrackedObjective(title='Current', step='find plaza', marker='tracking')
    event = dict(after=2, effect='maintenance', credited=False, place='task list', evidence='displayed')
    evidence.record(event, target)
    for i in range(3, 20):
        evidence.record(dict(event, after=i, effect='view_only'), None)
    facts = evidence.snapshot()
    assert facts.source == 2 and len(facts.outcomes) == 12
    assert not any(item['credited'] for item in facts.outcomes)
    client.finish.set()
    wait_for_reply(nav)
    assert nav.consult(3, [], [], facts=facts) is None
    wait_for_reply(nav)
    assert nav.events[0]['state'] == 'superseded'
    payload = json.loads(client.requests[-1]['prompt_text'])
    assert payload['last_tracked']['step'] == 'find plaza'
    assert payload['actual_outcomes'][-1]['index'] == 19
    assert nav.consult(4, [], [], facts=facts)['source'] == 3
    nav.close()
    archive = Archive(tmp_path/'bindings', 'app')
    strategy.tracked = facts.target
    archive.save(strategy)
    new = Strategy()
    archive.restore(new)
    reloaded = MissionEvidence(new.tracked)
    assert reloaded.snapshot().target == target and reloaded.snapshot().target_context()['historical']
    reloaded.record(dict(event, credited=True, effect='objective_changed'), None)
    assert reloaded.snapshot().target is None


def test_public_research_does_not_block_a_new_actor_and_the_planner_receives_it():
    obj = campaign()
    obj.options = LearningOptions(rounds=4, public_questions=['public title'])
    obj.config = FastActorConfig(max_steps=45)
    obj.strategy = Strategy()
    obj.scene = NS(controls=frozenset(['z']))
    obj.bindings = ControlMemory('isolated', None)
    obj.cancel.check = lambda: None
    obj.query = 'public title'
    obj.run.goal = 'private goal'
    obj.run.advisor = ParallelAdvisor(Planner(), share_image=True, progress=ProgressLedger(30))
    started, release = Event(), Event()
    notices = []

    def search(*, query, cancel):
        notices.append(query)
        started.set()
        assert release.wait(2)
        return dict(note='Look for landmark', sources=[dict(title='A', url='https://example.org')])

    actor = NS()
    obj.prepare(actor, Planner, search)
    assert started.wait(1) and notices == ['public title']
    assert actor.attempt and actor.config.max_steps == 36
    assert obj.run.advisor.planning_references() == ''
    release.set()
    until = monotonic()+2
    while not obj.run.advisor.planning_references() and monotonic() < until:
        sleep(.005)
    assert obj.run.advisor.planning_references() == 'Look for landmark'
    assert obj.run.advisor.close()['research']['status'] == 'completed'
    actor.attempt.navigator.close()


def test_not_reactivated_after_player_input_error_or_focus_loss():
    obj = campaign()
    obj.cancel.is_set = lambda: False
    for status in ('error', 'interrupted_by_user', 'needs_confirmation'):
        assert obj._can_review(NS(), NS(status=status), {}) == status
    obj.cancel.check = lambda: None
    obj.target = {}
    obj.owner = 'owner'
    obj.guard = NS(session=lambda *a, **kw: nullcontext())

    def changed(*args):
        from src.computer_use.contracts import ComputerUseError
        raise ComputerUseError('The game is no longer foreground.')

    obj.service = NS(
        call=changed,
        access=lambda cancel: nullcontext(),
        backend=NS(resolve=lambda window: dict(window, is_foreground=True)),
    )
    assert obj.refresh(None) is None
    assert obj.stop == 'foreground_verification_failed'


def test_await_foreground_does_not_activate_or_observe_non_target_windows(monkeypatch):
    from src.computer_use.fast_actor.learning import campaign as module
    obj = campaign()
    obj.target = {'id': 42}
    obj.cancel.check = lambda: None
    obj.guard = NS(session=lambda *a, **kw: nullcontext())
    obj.stop = None
    attempts = []
    def resolve(window):
        assert window is obj.target
        attempts.append('resolve')
        return dict(window, is_foreground=len(attempts) == 3)
    obj.service = NS(access=lambda cancel: nullcontext(), backend=NS(resolve=resolve))
    monkeypatch.setattr(module, 'sleep', lambda n: None)
    monkeypatch.setattr(module, 'report_tool_progress', lambda *a, **kw: None)
    obj._wait_for_target()
    assert len(attempts) == 3 and obj.stop is None and 'foreground_wait_ms' in obj.rounds[-1]
    obj.run.steering.revision += 1
    obj._wait_for_target()
    assert obj.stop == 'steered' and len(attempts) == 3


def test_uncertain_plan_supplies_a_one_time_probe_and_withdraws_old_route():
    client = Planner()
    client.finish.set()
    nav = Navigator(lambda: client, Event(), 'goal', Strategy())
    nav.consult(1, [], [])
    wait_for_reply(nav)
    assert nav.consult(2, [], [])['state'] == 'delivered'
    assert nav.stage['course']['objective'] == 'find steps'
    assert nav.consult(3, [], []) is None and nav.stage
    client.structured_review = lambda *a, **kw: Course(status='uncertain', objective='is this blocked?',
                                                        evidence='locked', verify='check seal')
    nav.consult(4, [], [])
    wait_for_reply(nav)
    reply = nav.consult(5, [], [])
    assert reply['state'] == 'probe_delivered' and reply['course']['verify'] == 'check seal'
    assert not nav.stage and 'last_estimate' not in nav.context
    assert nav.consult(6, [], []) is None
    nav.close()


def test_shared_route_memory_survives_a_long_detour_and_retires_at_the_next_objective():
    history = MissionEvidence(None)
    event = dict(after=2, effect='obstructed', credited=False, place='closed gate', evidence='wood bars',
                 from_node=8, to_node=8, revisit=8, controls=['w'], player_assisted=True, attribution='mixed',
                 player_actions=dict(actions=[dict(control='r', duration_ms=80, held=False)], incomplete=False))
    history.record(event, None)
    history.record(dict(event, after=3), None)
    for i in range(4, 21):
        history.record(dict(after=i, effect='view_only', credited=False, place='wall', evidence='moved'), None)
    evidence = history.snapshot()
    assert evidence.branches[0]['observations'] == 2 and evidence.branches[0]['attribution'] == 'mixed'
    assert evidence.demonstrations[-1]['player'] == [['r', 80, False]]
    client = Planner()
    client.finish.set()
    nav = Navigator(lambda: client, Event(), 'goal', Strategy())
    nav.consult(21, [], [], facts=evidence)
    wait_for_reply(nav)
    request = json.loads(client.requests[-1]['prompt_text'])
    assert request['assisted_views'][-1]['actor'] == ['w']
    assert request['branch_history'][-1]['place'] == 'closed gate'
    history.record(dict(after=22, effect='objective_changed', credited=True, place='tower', evidence='stage 2'), None)
    facts = history.snapshot()
    assert not facts.branches and not facts.demonstrations
    assert nav.consult(22, [], [], facts=facts) is None and nav.stage is None
    nav.close()
