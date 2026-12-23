"""Per-impact experiments become available before the next decision or episode review."""
from collections import Counter
from dataclasses import replace
from threading import Event
from types import SimpleNamespace as NS

import cv2
import numpy as np
import pytest

from src.computer_use.fast_actor.learning.archive import Archive, Journal
from src.computer_use.fast_actor.learning.damage_replay import DamageReplay
from src.computer_use.fast_actor.learning.impact_evidence import capture_intervention
from src.computer_use.fast_actor.learning.impact_store import parse_impact_lines
from src.computer_use.fast_actor.learning.motor_learning import MotorMemory
from src.computer_use.fast_actor.learning.receipt import short_advice
from src.computer_use.fast_actor.learning.recording import Edge
from src.computer_use.fast_actor.learning.strategy import Strategy
from src.computer_use.realtime.chunk_runner import ChunkRunner
from src.computer_use.realtime.impact import ImpactEvidence, ResponseWindow, TimingProposal
from src.computer_use.realtime.move_clock import GuardPlan, MoveClock, Prefix
from src.computer_use.realtime.phase_match import Study
from src.computer_use.realtime.player_evidence import PlayerTimeline
from src.computer_use.realtime.prefix_bank import PrefixBank
from src.computer_use.realtime.replay_kernel import propose_timing
from src.computer_use.realtime.resource_signal import Loss
from src.computer_use.realtime.short_horizon import ShortHorizon
from tests.test_computer_use_damage_replay import samples
from tests.test_computer_use_move_clock import NOTE, film


WINDOW = ResponseWindow(control='x', companion='v', earliest_ms=220, latest_ms=60, hold_ms=160)
PLAN = GuardPlan(**WINDOW.model_dump())


def observation(**changes):
    return ImpactEvidence(**(dict(key='a'*32, response=WINDOW, reaction_ms=25,
                                  before=.9, after=.8, press_lead_ms=-32) | changes))


def propose(evidence, horizon=350):
    phases = [dict(anchor=9, lead_ms=horizon)] if horizon else []
    return TimingProposal.model_validate(propose_timing(evidence.model_dump(), phases))


@pytest.mark.parametrize('change, finding, test', [
    ({}, 'late', 'advance'),
    (dict(press_lead_ms=270, release_lead_ms=110), 'released_early', 'delay'),
    (dict(press_lead_ms=100), 'overlap_with_drop', 'vary_lead'),
    (dict(press_lead_ms=None), 'no_press', 'first_trial'),
    (dict(overlap=True), 'shared_or_confounded', 'isolate_control'),
    (dict(missing_companion=True), 'incomplete_chord', 'complete_chord'),
])
def test_interventions_are_proposed_not_claimed(change, finding, test):
    proposal = propose(observation(**change))
    assert proposal.finding == finding and proposal.next_test == test
    assert 60 <= proposal.target_lead_ms <= 160
    assert proposal.after_anchor_ms + proposal.target_lead_ms == 350
    assert 'verified' not in proposal.model_dump()
    assert propose(observation(**change), 75).next_test == 'require_earlier_cue'
    assert propose(observation(**change), None).target_lead_ms is None


def test_no_assumptions_about_unarmed_controls():
    result = propose(observation(response=None, press_lead_ms=None))
    assert result.next_test == 'identify_response' and result.target_lead_ms is None
    # The current Actor can supply an unrelated control without restoring a previous key.
    active = GuardPlan(control='f', hold_ms=120, earliest_ms=160, latest_ms=60)
    assert 60 <= result.experiment(active, available_ms=90, pending=[]) <= 90


def test_burst_uses_discrete_lower_frame_and_real_edges():
    early = NS(loss=Loss(5, 200, 240, .9, .8), ms=240, segment=1)
    sample = NS(loss=Loss(25, 1000, 1040, .8, .6), ms=1040, segment=1)
    edges = [Edge(180, 1, 'x', True, 0, 0), Edge(220, 1, 'x', False, 0, 0),
             Edge(991, 2, 'v', True, 0, 0, 19), Edge(1015, 2, 'x', True, 0, 0, 19)]
    trial = dict(frame=19, reason='timed_guard', move=7, predicted_ms=1150, control='x', policy=2,
                 companion='v', lead_ms=120)
    ep = NS(frames=[early, sample], edges=edges, ages=[14.6], player_trace=None, short=NS(history=[trial]))
    actual = capture_intervention(ep, sample, PLAN)
    assert actual.gap_ms == 800 and actual.press_lead_ms == -15 and actual.predicted_error_ms == -150
    assert not actual.missing_companion and not actual.overlap
    ep.edges = [e for e in ep.edges if e.key != 'v']
    assert capture_intervention(ep, sample, PLAN).missing_companion
    trace = PlayerTimeline(['x', 'v'])
    trace.sample(dict(available=False, events=[]), 1040)
    ep.player_trace = trace
    assert capture_intervention(ep, sample, PLAN).overlap


def test_worker_persists_and_rearms_before_review_or_finish(tmp_path):
    archive = Archive(tmp_path/'profile', 'app')
    replay = DamageReplay()
    replay.persist = archive.record_impacts
    frames = list(samples())
    try:
        replay.submit(Loss(48, 1920, 1960, .9, .8), frames, 7, intervention=observation())
        with replay.condition:
            assert replay.condition.wait_for(lambda: bool(replay.jobs), timeout=12)
        assert replay.stats()['completed'] == 1, replay.stats()
        assert not replay.closed and replay.stats()['tasks'][0]['durable']
        journal = Journal.model_validate_json(archive.path.read_bytes())
        assert journal.latest == 0 and not journal.reviews
        persisted = parse_impact_lines(archive.impacts_path.read_bytes())
        assert len(persisted) == 1
        assert persisted[0].timing.next_test == 'advance'
        loaded = Archive(tmp_path/'profile', 'app')
        loaded.restore(Strategy())
        loaded.save(Strategy())
        assert loaded.impacts[0].timing == persisted[0].timing
        for studies in (replay.snapshot(), loaded.impacts):
            clock = MoveClock([])
            clock.experimenting = True
            image = np.zeros((120, 160, 3), np.uint8)
            seen = [event for f in frames[:48] if (event := clock.observe(
                f.frame, f.ms, f.segment, image, f.subjects, studies))]
            assert seen and all(not e.validated and e.impact_key == 'a'*32 for e in seen)
            hit = seen[0]
            short = ShortHorizon(frozenset(), ['x', 'v'], None)
            epoch = Event()
            short.publish(1, None)
            short.offer_contact(hit, clock.proposals[hit.impact_key], 1, 1., epoch)
            assert not short.appointment
            short.publish(2, None, guard=PLAN)
            short.offer_contact(hit, clock.proposals[hit.impact_key], 2, 1., epoch)
            due = short.appointment.due
            signal = NS(seq=hit.frame, captured=due, match=NS(generation=2))
            chunks = ChunkRunner()
            short.select(signal, epoch, chunks, due, .18)
            assert chunks.active_controls(due)[0] == {'x', 'v'}
            assert short.history[-1]['impact_key'] == 'a'*32
            assert short.history[-1]['experimental']
            assert short.history[-1]['lead_ms'] == studies[0].timing.target_lead_ms
    finally:
        replay.finish()


def test_explicit_review_binds_hit_to_move_without_inventing_a_success():
    clip = film()
    loss = Loss(21, 840, 880, .9, .8)
    timing = propose(observation())
    study = Study(frame=21, at_ms=840, tested=1, passes=1, candidates=[], timing=timing)
    clip = replace(clip, studies=(study,), samples=tuple(
        replace(s, loss=loss) if s.frame == 22 else s for s in clip.samples))
    memory = MotorMemory()
    row, = memory.advance(clip, [NOTE.model_copy(update=dict(outcome='hit'))], 'training')
    assert row['proposed_lead_ms'] == timing.target_lead_ms
    move = memory.moves[0]
    assert move.experiment(PLAN) == timing.target_lead_ms
    assert not move.validated and not move.trials
    assert move.experiment(PLAN, pending=[timing.target_lead_ms]) != timing.target_lead_ms


def test_multi_template_bank_matches_spatial_search_including_last_identity():
    random = np.random.default_rng(800)
    views = [random.integers(0, 255, (28, 48, 4), np.uint8) for _ in range(3)]
    templates = []
    for j in range(101):
        h, w = 4+j%19, 4+j%31
        data = random.integers(0, 255, (h, w, 4), np.uint8)
        if j == 100:
            data = views[1][-h:, -w:]
        templates.append(Prefix(width=w, height=h, features=data.tobytes().hex(), lead_ms=300,
                                threshold=.95, source=str(j)))
    bank = PrefixBank(templates)
    actual = bank.search(views)
    expected = [[cv2.minMaxLoc(cv2.matchTemplate(v, p.array(), cv2.TM_CCOEFF_NORMED))[1]
                 for p in templates] for v in views]
    np.testing.assert_allclose(actual, expected, atol=1.e-5)
    hits = list(bank.proposals(views, Counter()))
    assert len(hits) == 1 and hits[0][:2] == (1, 100)


def test_advice_with_expired_plan_or_partial_chord_is_not_a_complete_intervention():
    suggestions = [dict(frame=n, advice_source=n, used_note=True, status='armed', applied_frame=n+1)
                   for n in range(1, 4)]
    suggestions[0]['status'] = 'expired_encounter'
    trials = [dict(frame=4, actor_frame=2, control='x', companion='v', presses={'x':1}, state='finished'),
              dict(frame=5, actor_frame=3, control='x', companion='v', presses={'x':1,'v':1}, state='finished')]
    receipt = short_advice(dict(timing_choices=suggestions, trials=trials))
    assert receipt['short_used'] == [2, 3] and receipt['short_dispatched'] == [3]
