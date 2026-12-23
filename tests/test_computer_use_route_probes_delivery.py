"""Delivery topic binding, snapshot failure isolation, and retirement guards for Navigator."""
from __future__ import annotations

import json
from threading import Event
from types import SimpleNamespace

import pytest

from src.computer_use.fast_actor.learning.contracts import PublicGuide
from src.computer_use.fast_actor.learning.guide_catalog import GuideCatalog
from src.computer_use.fast_actor.learning.mission_evidence import Landmark, MissionEvidence
from src.computer_use.fast_actor.learning.navigation import Navigator, ResearchCourse
from src.computer_use.fast_actor.learning.strategy import Strategy
from src.runtime_cancellation import CancellationRequested
from tests.test_computer_use_mission_planning import wait_for_reply


def _sight(index: int) -> dict:
    return dict(after=index, effect='obstructed', credited=False, place='arch',
                evidence='locked bars', controls=['forward'])


@pytest.mark.parametrize('mode', ['normal', 'replace', 'remove', 'replace_own'])
def test_research_delivery_stays_bound_to_snapshot_topic_without_mutating_external_mapping(mode):
    calls, sent, entered, release = [], [], Event(), Event()
    offered = {2: 'original topic'}

    def answer(name, model, *args, **kwargs):
        assert name == 'plan_course' and model is ResearchCourse
        calls.append(json.loads(kwargs['prompt_text']).get('public_questions'))
        entered.set()
        assert release.wait(2)
        return model(
            status='uncertain', objective='find exit', verify='open doorway',
            evidence='wall', public_question=2,
        )

    client = SimpleNamespace(structured_review=answer, close=lambda: None)
    nav = Navigator(lambda: client, Event(), 'observe', Strategy(),
                    refresh_questions=lambda: offered, research=sent.append)
    facts = MissionEvidence(None)
    try:
        assert nav.consult(1, [], [], facts=facts.snapshot()) is None
        assert entered.wait(2)
        if mode == 'replace':
            offered[2] = 'different topic'
        elif mode == 'remove':
            del offered[2]
        elif mode == 'replace_own':
            nav.questions = {2: 'different topic'}
        release.set()
        wait_for_reply(nav)

        delivered = nav.consult(2, [], [], facts=facts.snapshot())
        assert delivered is not None and delivered['state'] == 'probe_delivered'
        assert delivered['public_question'] == 2 and delivered['research_started'] is True
        # Never expose raw query text in the Actor-facing event payload.
        assert 'original topic' not in json.dumps(delivered, ensure_ascii=False)
        assert calls == [{'2': 'original topic'}]
        assert sent == ['original topic']
        assert nav.questions == {}
        # External caller's dict is never cleared or mutated by Navigator.
        if mode == 'normal':
            assert offered == {2: 'original topic'}
        elif mode == 'replace':
            assert offered == {2: 'different topic'}
        elif mode == 'remove':
            assert offered == {}
        elif mode == 'replace_own':
            assert offered == {2: 'original topic'}
    finally:
        release.set()
        nav.close()


def test_unknown_public_question_reports_controlled_reason_preserves_probe_and_does_not_brick_navigator():
    calls, sent = [], []
    offered = {2: 'original topic'}

    def answer(name, model, *args, **kwargs):
        calls.append(model.__name__)
        if len(calls) == 1:
            return model(status='uncertain', objective='check gate?', verify='courtyard',
                         evidence='bars', public_question=None)
        if len(calls) == 2:
            return model(status='reorient', objective='flank', verify='stairs',
                         evidence='bars', public_question=9,
                         check=dict(outcome='untested', view=None, reason='no attempt'))
        return model(status='reorient', objective='flank', verify='stairs',
                     evidence='bars', public_question=2,
                     check=dict(outcome='untested', view=None, reason='still untested'))

    client = SimpleNamespace(structured_review=answer, close=lambda: None)
    nav = Navigator(lambda: client, Event(), 'goal', Strategy(),
                    refresh_questions=lambda: offered, research=sent.append)
    facts = MissionEvidence(None)
    facts.record(_sight(2), None)
    try:
        nav.consult(1, [], [], facts=facts.snapshot())
        wait_for_reply(nav)
        assert nav.consult(2, [], [], facts=facts.snapshot())['state'] == 'probe_delivered'
        assert nav.probes.current and nav.probes.current['source'] == 1

        # Source 4 returns unknown public_question=9 -> rejected in 1 call, controlled reason, probe intact.
        nav.consult(4, [], [], facts=facts.snapshot())
        wait_for_reply(nav)
        assert nav.consult(5, [], [], facts=facts.snapshot()) is None
        assert len(calls) == 2 and sent == []
        assert offered == {2: 'original topic'}
        assert nav.probes.current and nav.probes.current['source'] == 1
        failed = nav.events[1]
        assert failed['state'] == 'failed' and failed['retryable'] is True
        assert failed['error'] == 'Planner selected an unknown public research index.'
        assert '9' not in failed['error'] and 'original topic' not in failed['error']
        assert nav.error is None

        # Next fresh planning cycle at index 7 recovers cleanly and dispatches the frozen topic.
        nav.consult(7, [], [], facts=facts.snapshot())
        wait_for_reply(nav)
        delivered = nav.consult(8, [], [], facts=facts.snapshot())
        assert delivered and delivered['state'] == 'delivered' and delivered['research_started'] is True
        assert sent == ['original topic'] and offered == {2: 'original topic'}
    finally:
        nav.close()


@pytest.mark.parametrize('outcome', ['cancelled', 'stale', 'superseded'])
def test_cancelled_stale_and_superseded_plans_never_trigger_research_or_consume_questions(outcome):
    sent = []

    def answer(name, model, *args, **kwargs):
        return model(status='uncertain', objective='check gate?', verify='courtyard',
                     evidence='bars', public_question=0)

    client = SimpleNamespace(structured_review=answer, close=lambda: None)
    nav = Navigator(lambda: client, Event(), 'goal', Strategy(), questions=['guide topic'], research=sent.append)
    facts = MissionEvidence(None)
    try:
        nav.consult(1, [], [], facts=facts.snapshot())
        wait_for_reply(nav)
        if outcome == 'cancelled':
            nav.close()
            assert nav.consult(2, [], [], facts=facts.snapshot()) is None
        elif outcome == 'stale':
            assert nav.consult(6, [], [], facts=facts.snapshot()) is None
            assert nav.events[0]['state'] == 'stale'
        elif outcome == 'superseded':
            facts.record(_sight(2), None, Landmark(kind='area_entry', name='new hall', indicator='banner'))
            assert nav.consult(2, [], [], facts=facts.snapshot()) is None
            assert nav.events[0]['state'] == 'superseded'
        assert sent == []
        assert nav.questions == {0: 'guide topic'}
        assert nav.probes.current is None
    finally:
        nav.close()


def test_local_snapshot_failure_records_failed_receipt_without_wedging_active_or_crashing_actor():
    factory_called = []
    nav = Navigator(lambda: factory_called.append(True), Event(), 'observe', Strategy())
    try:
        assert nav.consult(1, [], [], incident={'invalid': object()}) is None
        assert factory_called == []
        assert nav.active is None
        assert len(nav.events) == 1
        failed = nav.events[0]
        assert failed['source'] == 1 and failed['state'] == 'failed' and failed['retryable'] is False
        assert failed['error'] == 'plan_snapshot_failed: TypeError'
        assert nav.error == failed['error']
        assert nav.close() == [failed]
    finally:
        nav.close()


def test_snapshot_guard_preserves_cancellation_and_does_not_swallow_delivery_research_errors():
    # 1) CancellationRequested inside snapshot preparation propagates cleanly.
    nav_cancel = Navigator(lambda: None, Event(), 'observe', Strategy())
    nav_cancel._build_snapshot = lambda *a, **kw: (_ for _ in ()).throw(CancellationRequested('stop'))
    try:
        with pytest.raises(CancellationRequested):
            nav_cancel.consult(1, [], [])
        assert nav_cancel.active is None and nav_cancel.events == []
    finally:
        nav_cancel.close()

    # 2) Authorization error from self.research during delivery is NOT swallowed by snapshot guard.
    def reject_research(query):
        raise ValueError('A guide request must select an authorized unanswered question.')

    client = SimpleNamespace(
        structured_review=lambda *a, **kw: ResearchCourse(
            status='uncertain', objective='check gate?', verify='courtyard', evidence='bars', public_question=0,
        ),
        close=lambda: None,
    )
    nav_auth = Navigator(lambda: client, Event(), 'goal', Strategy(),
                         questions=['guide topic'], research=reject_research)
    try:
        nav_auth.consult(1, [], [])
        wait_for_reply(nav_auth)
        with pytest.raises(ValueError, match='authorized unanswered question'):
            nav_auth.consult(2, [], [])
    finally:
        nav_auth.close()


@pytest.mark.parametrize('bad_catalog', [
    {True: 'CANARY bool'},
    {1.0: 'CANARY float'},
    {-1: 'CANARY neg'},
    {1: 'CANARY first', '1': 'CANARY second'},
    {'1': 'CANARY second', 1: 'CANARY first'},
    {1: None},
    {1: ' \t\n'},
    {1: ['CANARY list']},
    None,
    [(1, 'CANARY first'), (1, 'CANARY second')],
])
def test_corrupted_public_question_catalog_fails_snapshot_without_client_pending_or_probe_loss(bad_catalog):
    clients, queries = [], []
    nav = Navigator(
        lambda: clients.append(True), Event(), 'goal', Strategy(),
        refresh_questions=lambda: bad_catalog, research=queries.append,
    )
    nav.probes.delivered(dict(
        source=1, decision=2,
        course=dict(status='uncertain', objective='prior probe', verify='old gate'),
    ))
    facts = MissionEvidence(None).snapshot()
    try:
        assert nav.consult(4, [], [], facts=facts) is None
        assert nav.consult(5, [], [], facts=facts) is None
        assert clients == [] and queries == []
        assert nav.active is None
        assert nav.probes.current and nav.probes.current['source'] == 1
        assert len(nav.events) == 1
        ev = nav.events[0]
        assert ev['state'] == 'failed' and ev['retryable'] is False
        assert ev['error'].startswith('plan_snapshot_failed: ')
        assert 'CANARY' not in json.dumps(nav.events, ensure_ascii=False)
    finally:
        nav.close()


def test_refresh_questions_callback_exception_propagates_and_valid_zero_sparse_catalog_preserved():
    nav_err = Navigator(
        lambda: None, Event(), 'goal', Strategy(),
        refresh_questions=lambda: (_ for _ in ()).throw(RuntimeError('refresh boom')),
        research=lambda q: None,
    )
    try:
        with pytest.raises(RuntimeError, match='refresh boom'):
            nav_err.consult(1, [], [])
        assert nav_err.active is None and nav_err.events == []
    finally:
        nav_err.close()

    seen_prompts, queries = [], []
    offered = {0: 'CANARY zero topic', 4: 'CANARY sparse topic'}
    client = SimpleNamespace(
        structured_review=lambda name, model, *a, **kw: (
            seen_prompts.append(json.loads(kw['prompt_text'])['public_questions'])
            or model(status='on_course', objective='next', verify='door', evidence='light', public_question=0)
        ),
        close=lambda: None,
    )
    nav_ok = Navigator(lambda: client, Event(), 'goal', Strategy(),
                       refresh_questions=lambda: offered, research=queries.append)
    try:
        nav_ok.consult(1, [], [])
        wait_for_reply(nav_ok)
        delivered = nav_ok.consult(2, [], [])
        assert delivered and delivered['state'] == 'delivered' and delivered['research_started'] is True
        assert seen_prompts == [{'0': 'CANARY zero topic', '4': 'CANARY sparse topic'}]
        assert queries == ['CANARY zero topic']
        assert offered == {0: 'CANARY zero topic', 4: 'CANARY sparse topic'}
        assert 'CANARY' not in json.dumps(delivered, ensure_ascii=False)
    finally:
        nav_ok.close()


@pytest.mark.parametrize('status', ['on_course', 'uncertain'])
def test_revoked_research_authorization_preserves_prior_stage_probe_history_and_options(status):
    guide = GuideCatalog(PublicGuide(title='public', lookups=1), ['CANARY_A', 'CANARY_B'])
    sent, asked = [], []

    def research(topic):
        guide.reserve(topic, {})
        sent.append(topic)

    def answer(name, model, *a, **kw):
        asked.append(name)
        extra = {} if len(asked) == 1 else dict(check=dict(outcome='untested', view=None, reason='pending'))
        return model(
            status='on_course' if not extra else status,
            objective='old goal' if not extra else 'new goal',
            verify='marker', evidence='scene',
            public_question=1 if extra else None,
            **extra,
        )

    nav = Navigator(
        lambda: SimpleNamespace(structured_review=answer, close=lambda: None),
        Event(), 'goal', Strategy(),
        refresh_questions=lambda: guide.choices({}), research=research,
    )
    facts = MissionEvidence(None).snapshot()
    try:
        nav.consult(1, [], [], facts=facts)
        wait_for_reply(nav)
        assert nav.consult(2, [], [], facts=facts)['state'] == 'delivered'
        assert nav.stage['source'] == 1 and nav.probes.current['source'] == 1
        assert nav.context['last_estimate']['objective'] == 'old goal'

        nav.consult(4, [], [], facts=facts)
        wait_for_reply(nav)
        # Revoke eligibility before delivery via the public GuideCatalog.reserve API.
        guide.reserve('CANARY_B', {})
        with pytest.raises(ValueError, match='authorized budget'):
            nav.consult(5, [], [], facts=facts)

        assert sent == [] and len(asked) == 2
        assert nav.probes.current and nav.probes.current['source'] == 1
        assert len(nav.probes.recent) == 0
        assert nav.stage and nav.stage['source'] == 1
        assert nav.context['last_estimate']['objective'] == 'old goal'
        assert nav.questions == {0: 'CANARY_A', 1: 'CANARY_B'}
        last = nav.events[-1]
        assert last['state'] == 'failed' and last.get('research_started') is None
        assert last['error'] == 'research_authorization_failed: ValueError'
        assert 'CANARY' not in json.dumps(nav.events, ensure_ascii=False)
        assert 'authorized budget' not in json.dumps(nav.events, ensure_ascii=False)
    finally:
        nav.close()


@pytest.mark.parametrize('preempt', ['cancelled', 'stale', 'superseded'])
def test_cancel_stale_and_superseded_take_precedence_over_research_authorization(preempt):
    research_calls = []

    def fail_if_called(topic):
        research_calls.append(topic)
        raise AssertionError('research must not run for preempted plans')

    client = SimpleNamespace(
        structured_review=lambda name, model, *a, **kw: model(
            status='on_course', objective='next', verify='door', evidence='light', public_question=0,
        ),
        close=lambda: None,
    )
    nav = Navigator(lambda: client, Event(), 'goal', Strategy(),
                    questions=['topic a'], research=fail_if_called)
    facts = MissionEvidence(None)
    try:
        nav.consult(1, [], [], facts=facts.snapshot())
        wait_for_reply(nav)
        if preempt == 'cancelled':
            nav.close()
            assert nav.consult(2, [], [], facts=facts.snapshot()) is None
        elif preempt == 'stale':
            assert nav.consult(6, [], [], facts=facts.snapshot()) is None
            assert nav.events[0]['state'] == 'stale'
        else:
            facts.record(_sight(2), None, Landmark(kind='area_entry', name='hall', indicator='sign'))
            assert nav.consult(2, [], [], facts=facts.snapshot()) is None
            assert nav.events[0]['state'] == 'superseded'
        assert research_calls == []
    finally:
        nav.close()
