from dataclasses import replace
from types import SimpleNamespace as NS

import pytest

from src.computer_use.fast_actor.advisory import ParallelAdvisor
from src.computer_use.fast_actor.learning.effect_evidence import isolated_effects
from src.computer_use.fast_actor.learning.motor_learning import outcome
from src.computer_use.fast_actor.learning.move_retrieval import MoveRetrieval
from src.computer_use.fast_actor.learning.recording import Edge
from src.computer_use.fast_actor.learning.tactics import TimingWindow
from src.computer_use.fast_actor.progress import ProgressLedger
from src.computer_use.realtime.short_horizon import ShortHorizon
from src.computer_use.realtime.visual_events import VisualEvents
from tests.test_computer_use_advisory import Strategy, finish_request, tick
from tests.test_computer_use_move_clock import setup_guard, trained
from tests.test_computer_use_teaching import footage


@pytest.mark.parametrize('frame, loss', [(1542, 1815), (2212, 2574)])
def test_old_actions_expire_without_cancelling_other_work(frame, loss):
    visual = VisualEvents()
    review = visual.review
    visual.publish('gauge_lost', NS(seq=loss), 2, effect='notice')
    visual.acknowledge()
    assert visual.expired(frame, measuring=True, tracking=False) == 'gauge_lost'
    assert not visual.expired(frame, measuring=False, tracking=False)
    assert not visual.expired(loss+1, measuring=True, tracking=False)
    assert not review.is_set()


@pytest.mark.parametrize('blocked', [True, False])
def test_timed_chord_and_attribution(blocked):
    _, epoch, chunks, f, move = setup_guard()
    short = ShortHorizon(frozenset(), {'x', 'v'}, None)
    plan = TimingWindow(binding=1, companion=2, earliest_ms=160, latest_ms=80, hold_ms=120,
                        interrupt=True).plan({1: ['combat', 'x'], 2: ['play', 'v']})
    short.publish(1, None, guard=plan)
    short.offer_contact(f, move, 1, 2., epoch)
    if blocked:
        short.resource_blocks = frozenset({'v'})
    due = short.appointment.due
    short.select(NS(seq=20, captured=due, match=NS(generation=1)), epoch, chunks, due, .1)
    event = short.history[-1]
    if blocked:
        assert event['state'] == 'learned_unavailable' and chunks.reflex is None
        return
    assert chunks.active_controls(due)[0] == {'x', 'v'}
    for key in ('x', 'v'):
        chunks.record_press(key, origin=f'reflex:{chunks.reflex.reason}', reflex=chunks.reflex)
    chunks.active_controls(due+.2)
    edges = tuple(Edge(t, 1, key, True, 0, 0, f.frame) for t, key in [(720, 'v'), (721, 'x')])
    clip = replace(footage(), trials=(event,), inputs=edges)
    def assess(c):
        return outcome(c, f, NS(outcome='evade'), 840, NS(ms=600), move)
    assert assess(replace(clip, inputs=edges[:1])) == 'incomplete_chord'
    assert assess(replace(clip, inputs=(Edge(590, 1, 'b', True, 0, 0), *edges))) == 'late_or_confounded'
    assert assess(clip) == 'evade'
    assert move.trials[-1].actual_ms == 119 and move.trials[-1].companion == 'v'


def test_unlimited_focus_preserves_contact_and_fresh_learning():
    move = trained().moves[0]
    moves = [move.model_copy(update=dict(number=n)) for n in range(11, 0, -1)]
    memory = MoveRetrieval(moves)
    memory.clock.cooldown[11] = 241
    assert list(memory.clock.moves) == list(range(11, 0, -1))
    memory.recall(list(range(1, 12)), 20)
    memory.refresh(moves)
    assert memory.pinned == tuple(range(1, 12)) and len(memory.clock.moves) == 11
    assert memory.clock.cooldown[11] == 241
    with pytest.raises(ValueError):
        memory.recall([90], 30)


def test_effects_require_clean_observations_and_separate_idle_drift():
    film = footage()
    frames = tuple(replace(s, level=.5 if s.frame <= 4 else .8) for s in film.samples)
    film = replace(film, samples=frames)
    windows = [dict(down=410, up=440, key='v', policy=1)]
    effect, = isolated_effects(film, windows)
    assert effect['change'] == .3 and effect['prior_idle_change'] == 0
    assert not isolated_effects(film, windows, through=450)
    assert not isolated_effects(film, windows+[dict(down=420, up=None, key='x')])
    assert not isolated_effects(replace(film, player_actions=dict(incomplete=True)), windows)


def test_delayed_same_phase_advice_becomes_history(monkeypatch):
    import src.computer_use.fast_actor.advisory as module
    from threading import Event
    advisor = ParallelAdvisor(Strategy(), share_image=True, progress=ProgressLedger(None))
    tick(advisor, live=True)
    args = dict(scope=(0, 1), live=True, goal='test', steering=[], trace=[], cancel=Event(),
                images=[('viewport', 'image/jpeg', 'abc')], measuring=True)
    advisor.consult(**args, controls=['w'])
    finish_request(advisor)
    observed = advisor._ready[0].started
    monkeypatch.setattr(module, 'monotonic', lambda: observed+18)
    assert 'historical hypothesis' in advisor.consult(**args)
    assert advisor.receipt().source == 2
    assert advisor.close()['deliveries'][0]['historical']


@pytest.mark.parametrize('lag', [4.41, 6.40, 1.61, 2.00, 8.07, 4.39, 8.02])
def test_last_possible_lead_reserves_dispatch_time(monkeypatch, lag):
    short, epoch, chunks, forecast, move = setup_guard()
    short.appointment = None
    monkeypatch.setattr(type(move), 'experiment', lambda self, plan, **kw: plan.latest_ms)
    short.offer_contact(forecast, move, 1, 2., epoch, age_ms=35)
    item = short.appointment
    now = item.due+lag/1000
    assert now < item.end
    short.select(NS(seq=20, captured=now, match=NS(generation=1)), epoch, chunks, now, .1)
    assert chunks.active_controls(now)[0] == {'f'}


def test_measured_experiment_expires_without_interrupting_independent_guards():
    short, epoch, chunks, f, move = setup_guard()
    short.retire_measured_choices(1)
    assert short.appointment and short.guard
    short.publish(2, None, guard=short.guard, measuring=True)
    short.offer_contact(f, move, 2, 2., epoch, age_ms=200)
    assert short.opportunities[-1]['status'] == 'insufficient_lead'
    short.offer_contact(f, move, 2, 2., epoch, age_ms=50)
    assert short.appointment
    short.retire_measured_choices(2)
    assert not short.guard and not short.appointment and short.allow_experiment
    assert not epoch.is_set()


def test_contextual_prompt_cannot_cross_retired_measurement():
    from tests.test_computer_use_tactical_actor import Model, session
    actor, episode, sample, epoch = session(Model(), NS(fast_note=None))
    short = episode.short
    short.publish(4, None, allow_prompt=True)
    actor.armed_epoch = epoch
    actor.watch = NS(measured=True, source_frame=1299)
    short.prompt = (NS(watch=actor.watch), sample, 0, epoch)
    short.retire_measured_choices(4)
    actor.apply(short, epoch, 4, 2722, after=2721)
    assert actor.watch is None and short.prompt is None
    assert short.allow_prompt and not epoch.is_set()


def test_prearmed_tactical_choice_binds_on_measurement_entry():
    from src.computer_use.realtime.key_prompt import Watch
    from tests.test_computer_use_tactical_actor import Model, session
    actor, episode, sample, epoch = session(Model(), NS(fast_note=None))
    short = episode.short
    short.publish(1, None, allow_prompt=True, allow_experiment=True)
    actor.armed_epoch = epoch
    actor.watch = Watch('f', NS(), 80, 1)
    short.guard = setup_guard()[0].guard
    short.guard_source = 1
    actor.apply(short, epoch, 1, 544, measuring=True)
    assert short.measured_guard and actor.watch.measured
    short.retire_measured_choices(1)
    actor.apply(short, epoch, 1, 902, after=901)
    assert not short.guard and not actor.watch and not epoch.is_set()
