"""Check advice delivery, timing delegation, invalidation and actual local dispatch."""
from dataclasses import replace
import json
from threading import Event
from time import monotonic
from types import SimpleNamespace as NS

import pytest

from src.computer_use.fast_actor.advisory import ParallelAdvisor
from src.computer_use.fast_actor.learning.tactics import Choice, TacticalActor
from src.computer_use.fast_actor.progress import ProgressLedger
from src.computer_use.realtime.chunk_runner import ChunkRunner
from src.computer_use.realtime.move_clock import Forecast, Move
from src.computer_use.realtime.short_horizon import ShortHorizon
from tests.test_computer_use_advisory import Strategy, finish_request, tick
from tests.test_computer_use_teaching import footage


def session(client, advisor):
    bindings = NS(context=lambda controls: [
        ['menu', 'f', 'press', 'map', 'label', None],
        ['play', 'w', 'press', 'skip', 'denied', None],
        ['combat', 'f', 'hold', 'block', 'observed', None]])
    actor = TacticalActor(lambda: client, 'test', advisor, bindings)
    short = ShortHorizon(frozenset(), {'f', 'w'}, lambda *args: None)
    move = Move.model_construct(number=3, name='arc', prefixes=[])
    episode = NS(short=short, clock=NS(moves={3: move}))
    return actor, episode, replace(footage().samples[1], policy=0), Event()


class Model:
    def __init__(self):
        self.started, self.release = Event(), Event()
        self.prompts = []

    def structured_review(self, name, model, instructions, description, *, images, prompt_text, cancel, constrain):
        self.prompts.append(json.loads(prompt_text))
        schema = model.model_json_schema()
        constrain(schema)
        assert schema['$defs']['TimingWindow']['properties']['binding']['enum'] == [1]
        self.started.set()
        assert self.release.wait(2)
        return Choice(interaction=None, experiment=dict(binding=1, earliest_ms=200, latest_ms=70, hold_ms=180, interrupt=True),
                      used_note=bool(self.prompts[-1]['advice']), reason='Test calibrated timing')

    def close(self):
        pass


def test_advice_reaches_short_actor_without_waiting_for_next_main_decision():
    reviewer = ParallelAdvisor(Strategy(), share_image=True, progress=ProgressLedger(30))
    tick(reviewer, live=True)
    reviewer.consult(scope=(0, 1), live=True, goal='test', steering=[], trace=[], cancel=Event(),
                     images=[('frame', 'image/jpeg', 'abc')], controls=['f'], measuring=True)
    finish_request(reviewer)
    model = Model()
    actor, episode, sample, epoch = session(model, reviewer)
    short = episode.short
    actor.tick(episode, sample, epoch, Event())
    assert model.started.wait(1)
    assert model.prompts[0]['advice'] == 'check totals'
    assert reviewer.receipt().source is None
    assert short.guard is None
    model.release.set()
    actor.workers[0].join(2)
    actor.tick(episode, sample, epoch, Event())
    short.publish(1, None, allow_experiment=True)
    actor.apply(short, epoch, 1, 3)
    assert short.guard.control == 'f'
    assert not short.history
    f = Forecast(3, 4, 300, 600, .8, 1., False)
    short.offer_contact(f, episode.clock.moves[3], 1, 10., epoch)
    assert short.opportunities[-1]['status'] == 'scheduled'
    chunks = ChunkRunner()
    now = short.appointment.due
    short.select(NS(seq=5, captured=now, match=NS(generation=1)), epoch, chunks, now, .1)
    assert chunks.active_controls(now)[0] == {'f'}
    chunks.record_press('f', origin=f'reflex:{chunks.reflex.reason}', reflex=chunks.reflex)
    assert short.history[-1]['actor_frame'] == sample.frame and short.history[-1]['presses'] == {'f': 1}
    assert actor.close()[0]['status'] == 'armed'
    assert reviewer.consult(scope=(0, 1), live=True, goal='test', steering=[], trace=[], cancel=Event(),
                            images=[('frame', 'image/jpeg', 'abc')], controls=['f'], measuring=True)
    assert reviewer.receipt().source == 2
    reviewer.close()


@pytest.mark.parametrize('case', ['epoch', 'override', 'decline', 'stale', 'scope', 'generation'])
def test_no_late_or_conflicting_choice(case):
    model = Model()
    model.release.set()
    actor, episode, sample, epoch = session(model, NS(fast_note=None))
    short = episode.short
    actor.tick(episode, sample, epoch, Event())
    actor.workers[0].join(2)
    actor.tick(episode, sample, epoch, Event())
    assert actor.proposal
    original = actor.proposal.plan.model_copy(update={'control': 'w'}) if case == 'override' else None
    generation = 2 if case == 'generation' else 1
    short.publish(generation, None, guard=original, allow_experiment=case != 'decline')
    if case == 'epoch':
        epoch.set()
    if case == 'stale':
        actor.proposal = replace(actor.proposal, started=monotonic()-11)
    if case == 'scope':
        short.controls = frozenset({'w'})
    actor.apply(short, epoch, generation, 3)
    assert short.guard is original
    actor.close()


def test_forecast_without_active_policy_or_with_insufficient_lead_has_reason():
    actor, episode, sample, epoch = session(Model(), NS(fast_note=None))
    short = episode.short
    forecast = Forecast(3, 4, 300, 345, .8, 1., False)
    move = episode.clock.moves[3]
    short.offer_contact(forecast, move, 0, 1., epoch)
    assert short.opportunities[-1]['status'] == 'no_policy'
    from src.computer_use.realtime.move_clock import GuardPlan
    short.publish(1, None, guard=GuardPlan(control='f', earliest_ms=200, latest_ms=70, hold_ms=180))
    short.offer_contact(forecast, move, 1, 1., epoch)
    assert short.opportunities[-1]['status'] == 'insufficient_lead'
    assert not short.appointment
    actor.close()


@pytest.mark.parametrize('interrupt,tail,expected', [
    (True, 'w', True), (False, 'w', False), (True, 'x', False)])
def test_guard_can_yield_redundant_presses_but_not_a_different_follow_up(interrupt, tail, expected):
    from src.computer_use.realtime.move_clock import GuardPlan
    from src.computer_use.realtime.color_cues import ColorCue
    actor, episode, sample, epoch = session(Model(), NS(fast_note=None))
    short = episode.short
    chunks = ChunkRunner()
    cue = ColorCue(region=dict(x=0, y=0, width=90, height=15), hue=50, rise=.1, control='w',
                   hold_ms=60, follow_up=[dict(control=tail, at_ms=280)])
    event = dict(frame=1, presses={}, state='active')
    chunks.trigger_reflex(cue.response(), 'test_response', 1., cooldown_ms=0, cue=cue, event=event)
    chunks.record_press('w', origin=f'reflex:{chunks.reflex.reason}', reflex=chunks.reflex)
    short.publish(1, None, guard=GuardPlan(control='f', earliest_ms=200, latest_ms=70,
                                           hold_ms=180, interrupt=interrupt))
    short.offer_contact(Forecast(3, 4, 300, 600, .8, 1., False), episode.clock.moves[3], 1, 1., epoch)
    due = short.appointment.due
    short.select(NS(seq=5, captured=due, match=NS(generation=1)), epoch, chunks, due, .1)
    assert (chunks.reflex.reason == 'timed_guard') == expected
    assert (event['state'] == 'withdrawn') == expected
    actor.close()


def test_short_actor_receives_visual_notice_after_main_review_acknowledges_it():
    from src.computer_use.realtime.visual_events import VisualEvents
    model = Model()
    model.release.set()
    actor, episode, sample, epoch = session(model, NS(fast_note=None))
    episode.short.publish(1, None, allow_experiment=True)
    sample = replace(sample, policy=1, frame=8)
    actor.observed_policy, actor.epoch = 1, epoch
    bus = VisualEvents()
    bus.publish('gauge_lost', NS(seq=8), 1, effect='notice')
    bus.acknowledge()
    assert not bus.pending()
    assert not bus.for_tactics(0, 2, 8) and not bus.for_tactics(0, 1, 7)
    notices = bus.for_tactics(actor.seen_visual, 1, sample.frame)
    actor.tick(episode, sample, epoch, Event(), notices=notices)
    actor.workers[0].join(2)
    assert model.prompts[0]['visual_events'][0]['kind'] == 'gauge_lost'
    assert not bus.for_tactics(actor.seen_visual, 1, 9)
    actor.tick(episode, replace(sample, frame=9), epoch, Event())
    actor.apply(episode.short, epoch, 1, 10)
    assert episode.short.guard.control == 'f'
    assert actor.close()[0]['visual_events'] == [1] and not epoch.is_set()


def test_armed_entry_preserves_actor_choice_but_not_previous_prediction():
    model = Model()
    model.release.set()
    actor, episode, sample, epoch = session(model, NS(fast_note=None))
    short = episode.short
    actor.tick(episode, sample, epoch, Event())
    actor.workers[0].join(2)
    actor.tick(episode, sample, epoch, Event())
    short.publish(1, None, allow_experiment=True)
    actor.apply(short, epoch, 1, 3)
    short.offer_contact(Forecast(3, 4, 300, 600, .8, 1., False), episode.clock.moves[3], 1, 10., epoch)
    assert short.appointment
    short.entered(5)
    actor.apply(short, epoch, 1, 5)
    assert short.guard.control == 'f' and not short.appointment
    epoch.set()
    actor.apply(short, Event(), 1, 6)
    assert not short.guard
    actor.close()


def test_new_advice_does_not_queue_behind_busy_observation_or_get_overwritten():
    from src.computer_use.fast_actor.advice_contracts import TacticalNote
    slower, faster = Model(), Model()
    faster.release.set()
    advisor = NS(fast_note=None)
    actor, episode, sample, epoch = session(slower, advisor)
    actor.tick(episode, sample, epoch, Event())
    assert slower.started.wait(1)
    actor.factory = lambda: faster
    advisor.fast_note = TacticalNote(7, monotonic(), monotonic(), 'new observation', Event())
    actor.tick(episode, replace(sample, frame=3), epoch, Event())
    assert faster.started.wait(1) and not slower.release.is_set()
    actor.workers[1].join(2)
    actor.tick(episode, replace(sample, frame=4), epoch, Event())
    assert actor.proposal.event['advice_source'] == 7
    slower.release.set()
    actor.workers[0].join(2)
    actor.tick(episode, replace(sample, frame=5), epoch, Event())
    assert actor.events[0]['status'] == 'obsolete'
    assert actor.proposal.event['advice_source'] == 7
    actor.close()
