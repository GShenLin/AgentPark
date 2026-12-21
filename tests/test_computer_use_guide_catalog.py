"""Public index, visual choices, and searches are separate data channels."""
import json
from threading import Event
from time import monotonic, sleep
from types import SimpleNamespace as NS

import pytest

from src.computer_use.fast_actor.advisory import ParallelAdvisor
from src.computer_use.fast_actor.contracts import FastActorConfig
from src.computer_use.fast_actor.learning.bindings import ControlMemory
from src.computer_use.fast_actor.learning.contracts import LearningOptions, PublicGuide
from src.computer_use.fast_actor.learning.guide_catalog import GuideCatalog, Index, Topic
from src.computer_use.fast_actor.learning.navigation import Course, ResearchCourse
from src.computer_use.fast_actor.learning.strategy import Strategy
from src.computer_use.fast_actor.progress import ProgressLedger
from tests.test_computer_use_mission_planning import campaign, wait_for_reply


def answer(note):
    return dict(note=note, sources=[dict(title='Public', url='https://example.org')])


def until(fn):
    stop = monotonic()+3
    while monotonic() < stop:
        if fn():
            return
        sleep(.005)
    pytest.fail('Worker did not report completion.')


def test_public_questions_do_not_implicitly_grant_followups():
    assert LearningOptions(public_questions=['seed']).public_guide is None
    for title, n in [('  ', 1), ('bad\nname', 2), ('Book', 0), ('Book', '1')]:
        with pytest.raises(ValueError):
            PublicGuide(title=title, lookups=n)
    with pytest.raises(ValueError, match='seed'):
        LearningOptions(public_guide=PublicGuide(title='Book', lookups=1))


def index_client(callback):
    return NS(structured_review=callback, close=lambda: None)


def test_index_requires_exact_public_provenance_and_limits_cumulative_requests():
    seen = []
    def read(name, schema, *args, **kw):
        assert name == 'index_public_guide' and schema is Index
        assert kw['images'] == []
        seen.append(kw['prompt_text'])
        return Index(topics=[Topic(name=s, source=i, kind='place') for i,s in [
            (0, '古桥'), (0, 'Secret'), (0, 'LinkPath'), (0, 'East Camp'),
            (0, 'fake.command'), (1, '古桥'), (0, 'IgnoredCode'), (0, '古桥')]])
    catalog = GuideCatalog(PublicGuide(title='Book', lookups=1), ['seed'])
    answers = dict(seed=answer('古桥 [East Camp](https://example.org/LinkPath) fake.command `IgnoredCode`'),
                   unrelated=answer('Secret'))
    catalog.refresh(lambda: index_client(read), answers, Event())
    until(lambda: not catalog.active)
    assert len(seen) == 1 and all(x not in seen[0] for x in ('Secret','LinkPath','IgnoredCode'))
    assert [origin['label'] for origin in catalog.entries.values()] == ['古桥','East Camp']
    assert catalog.finish_attempt()[0]['rejected'] == 5
    choices = catalog.choices(answers)
    assert list(choices) == [1,2]
    for bad in ('seed', 'unrelated', choices[1]+' extra'):
        with pytest.raises(ValueError):
            catalog.reserve(bad, answers)
    assert catalog.reserve(choices[2], answers)['source'] == 'seed'
    assert not catalog.choices(answers)
    with pytest.raises(ValueError):
        catalog.reserve(choices[1], answers)
    catalog.refresh(lambda: pytest.fail('No extra call at budget'), answers, Event())


def test_a_late_public_index_cannot_enter_the_next_attempt():
    entered, release, closed = Event(), Event(), Event()
    def read(*args, **kwargs):
        entered.set()
        assert release.wait(2)
        return Index(topics=[Topic(name='Old Bridge', source=0, kind='place')])
    book = GuideCatalog(PublicGuide(title='Book',lookups=1), ['seed'])
    answers = dict(seed=answer('Old Bridge'))
    book.refresh(lambda: NS(structured_review=read, close=closed.set), answers, Event())
    assert entered.wait(1)
    receipt = book.finish_attempt()
    release.set()
    assert closed.wait(1)
    assert receipt[0]['status'] == 'cancelled' and not book.entries and not book.indexed


def test_a_public_index_error_is_explicit_and_does_not_retry_every_view():
    def broken():
        raise RuntimeError('test')
    book = GuideCatalog(PublicGuide(title='Book', lookups=3), ['seed'])
    book.refresh(broken, dict(seed=answer('Bridge')), Event())
    until(lambda: not book.active)
    book.refresh(broken, dict(seed=answer('Bridge')), Event())
    events = book.finish_attempt()
    assert len(events) == 1 and events[0]['status'] == 'failed' and events[0]['error']


def test_planner_can_search_a_second_public_topic_without_ending_play_or_exposing_private_context():
    obj = campaign()
    obj.options = LearningOptions(public_questions=['seed'],
                                  public_guide=PublicGuide(title='Story', lookups=1))
    obj.guide = GuideCatalog(obj.options.public_guide, obj.options.public_questions)
    obj.config = FastActorConfig(max_steps=45)
    obj.strategy = Strategy()
    obj.scene = NS(controls=frozenset(['e']))
    obj.bindings = ControlMemory('game', None)
    obj.cancel.check = lambda: None
    obj.query = None
    obj.run.goal = 'private destination'
    sent = []
    released = Event()
    def search(*, query, cancel):
        sent.append(query)
        if len(sent) == 1:
            assert released.wait(3)
        return answer('Old Bridge')
    def review(name, schema, *args, **kw):
        if name == 'index_public_guide':
            assert 'private' not in kw['prompt_text'] and not kw['images']
            return Index(topics=[Topic(source=0, name='Old Bridge', kind='place')])
        assert name == 'plan_course'
        body = json.loads(kw['prompt_text'])
        assert body['goal'] == 'private destination'
        selection = {}
        if schema is ResearchCourse:
            selection['public_question'] = int(next(iter(body['public_questions'])))
        else:
            assert schema is Course
        return schema(status='uncertain', objective='look', verify='bridge', evidence='river', **selection)
    obj.run.advisor = ParallelAdvisor(index_client(review), share_image=True, progress=ProgressLedger(None))
    actor = NS()
    obj.prepare(actor, lambda: index_client(review), search)
    nav = actor.attempt.navigator
    try:
        for turn in (1,4,7,10,13):
            nav.consult(turn, [], ['private keypress'])
            wait_for_reply(nav)
            nav.consult(turn+1, [], [])
            if turn == 1:
                until(lambda: sent == ['seed'])
            if turn == 4:
                assert sent == ['seed'] and not nav.questions
                released.set()
                until(lambda: obj.run.advisor.planning_references())
            if turn == 7:
                until(lambda: obj.guide.entries)
            if turn == 10:
                until(lambda: len(sent)==2 and obj.run.advisor.planning_references().count('Old Bridge') == 2)
        assert list(obj.strategy.answers) == sent
        assert obj.lookups[1]['indexed_from']['source'] == 'seed'
        assert sent[1].startswith('Story | Old Bridge |') and 'private' not in str(sent)
        assert obj.query is None and not nav.questions
    finally:
        released.set()
        nav.close()
        obj.guide.finish_attempt()
        obj.run.advisor.close()
