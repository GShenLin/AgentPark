"""The learner is exercised on synthetic footage without any device or input driver."""
from dataclasses import replace
from threading import Condition, Event
from time import monotonic, sleep

import pytest

from src.computer_use.fast_actor.learning.field_trials import DetectorBank
from src.computer_use.fast_actor.learning.incident_review import IncidentLearner, IncidentReview
from src.computer_use.fast_actor.learning.recording import Episode
from src.computer_use.fast_actor.learning.replay import fingerprint
from tests.test_computer_use_temporal_objects import BAR, SIZE, SPEC, scene


def sample(episode, offset=0, x=60, damage=True):
    for i in range(145):
        seq = offset+i
        record = episode.sample(seq, seq*65, scene(i, x=x, damage=damage), 1)
        episode.incidents.observe(episode, record)


def test_disjoint_recordings_survive_ring_eviction_with_explicit_overflow():
    e = Episode(SIZE, BAR, (), frozenset(), ['w'])
    sample(e)
    first = e.incidents.ready[0]
    assert len(first.losses) == 1 and first.losses[0].frame == 60
    sample(e, 600)
    assert e.frames[0].frame > first.samples[-1].frame
    assert first.samples[-1].frame < e.incidents.ready[-1].samples[0].frame
    for i in range(2, 4):
        sample(e, i*600)
    assert e.incidents.skipped == 2
    assert [r.losses[0].frame for r in e.incidents.ready] == [1260, 1860]
    assert not first.after(first.samples[-1].frame).samples


class Reader:
    def __init__(self):
        self.started, self.release, self.closed = Event(), Event(), Event()

    def structured_review(self, name, schema, *args, **kwargs):
        assert name == 'review_incident' and schema is IncidentReview and kwargs['images']
        self.started.set()
        assert self.release.wait(2)
        return IncidentReview(state='danger', evidence_frame=60, evidence='lost energy',
                              response_effect='no response', next_test='compare onset', verify='energy',
                              designs=[SPEC.model_copy(update={'example': 54})])

    def close(self):
        self.closed.set()


def finished(worker):
    until = monotonic()+2
    while monotonic() < until:
        with worker.lock:
            if not worker.active:
                return
        sleep(.005)
    pytest.fail('incident worker stuck')


def test_ready_after_last_decision_is_retained_without_live_credit():
    from src.computer_use.fast_actor.learning.strategy import Strategy
    reader = Reader()
    worker = IncidentLearner(lambda: reader, Event(), 'goal')
    strategy = Strategy()
    episode = Episode(SIZE, BAR, (), frozenset(), ['w'])
    sample(episode)
    reader.release.set()
    worker.consult(episode, Condition(), strategy.detectors, 3, {})
    finished(worker)
    event, = worker.close()
    assert event['status'] == 'undelivered'
    worker.collect_after_play(episode, strategy)
    worker.collect_after_play(episode, strategy)
    assert event['status'] == 'post_play' and 'available_at' not in event
    assert len(strategy.detectors.rules) == len(strategy.incidents) == 1
    assert episode.learned_through == event['last'] and not episode.predictors
    assert not episode.clip().after(episode.learned_through).losses


def test_async_shadow_learning_and_validation_during_an_uninterrupted_attempt():
    reader = Reader()
    worker = IncidentLearner(lambda: reader, Event(), 'reach goal')
    cond, original = Condition(), DetectorBank()
    e = Episode(SIZE, BAR, (), frozenset(), ['w'])
    sample(e)
    assert worker.consult(e, cond, original, 3, {}) is original and reader.started.wait(1)
    assert worker.consult(e, cond, original, 4, {}) is original
    assert not original.rules and not e.short.eligible
    reader.release.set()
    finished(worker)
    bank = worker.consult(e, cond, original, 5, {})
    assert reader.closed.is_set() and len(bank.rules) == 1 and not original.rules, worker.events
    assert worker.latest['evidence_frame'] == 60
    assert not bank.eligible and not e.short.eligible
    # A second independently captured event. Validate without training a replacement.
    sample(e, 600, x=140)
    test = e.incidents.ready.popleft()
    assert test.samples[0].frame > e.learned_through
    assert bank.advance(test, (), fingerprint(test), None)[0]['eligible']
    e.install(bank, test.samples[-1].frame)
    assert e.short.eligible == frozenset({1}) and not e.short.trial
    with pytest.raises(ValueError, match='order'):
        e.install(bank, test.samples[-1].frame)
    # Negative evidence must also reach the learner even in the absence of a loss.
    sample(e, 1200, x=145, damage=False)
    assert e.incidents.ready and not e.incidents.ready[0].losses
    worker.consult(e, cond, bank, 6, {})
    finished(worker)
    updated = worker.consult(e, cond, bank, 7, {})
    assert not updated.eligible and not e.short.eligible
    assert worker.close()[-1]['changes'][0]['suspended'] == 'unmatched_or_late'


def test_unseen_frames_and_unobserved_holdouts_do_not_count():
    e = Episode(SIZE, BAR, (), frozenset(), ['w'])
    sample(e)
    clip = e.incidents.ready.popleft()
    bank = DetectorBank()
    bank.advance(clip, [SPEC], fingerprint(clip), None)
    copy = replace(clip, samples=clip.samples[1:])
    assert bank.advance(copy, (), fingerprint(copy), None)[0]['status'] == 'incomplete_coverage'
    assert not bank.eligible
    report = IncidentReview(state='danger', evidence_frame=500, evidence='damage', response_effect='none',
                            next_test='watch', verify='energy', designs=[])
    with pytest.raises(ValueError, match='undisplayed'):
        report.check({1, 2})


def test_cancelled_learning_cannot_publish_into_another_session():
    reader = Reader()
    worker = IncidentLearner(lambda: reader, Event(), 'goal')
    e = Episode(SIZE, BAR, (), frozenset(), ['w'])
    sample(e)
    bank, cond = DetectorBank(), Condition()
    worker.consult(e, cond, bank, 3, {})
    assert reader.started.wait(1)
    assert worker.close()[0]['status'] == 'cancelled'
    reader.release.set()
    assert reader.closed.wait(1)
    assert worker.consult(e, cond, bank, 4, {}) is bank
    assert not worker.latest and not e.predictors
