"""Portable regressions for competing independent timed_guard trials reusing the same primary or companion key."""
from types import SimpleNamespace as NS

import pytest

from src.computer_use.fast_actor.learning.impact_evidence import capture_intervention
from src.computer_use.fast_actor.learning.recording import Episode
from src.computer_use.fast_actor.learning.recording_types import Edge, Sample
from src.computer_use.realtime.drive import DriveScheduler
from src.computer_use.realtime.drive_contracts import Drive, DriveMatch
from src.computer_use.realtime.impact import ImpactEvidence, ResponseWindow, TimingProposal
from src.computer_use.realtime.move_clock import Forecast, GuardFallback, GuardPlan, MoveClock
from src.computer_use.realtime.phase_match import Study
from src.computer_use.realtime.policy import Box, Signal, Tuning
from src.computer_use.realtime.replay_kernel import propose_timing
from src.computer_use.realtime.resource_signal import Loss
from src.computer_use.realtime.trajectory import Motion


def _proposal(ev: ImpactEvidence, anchor: int) -> TimingProposal:
    return TimingProposal.model_validate(propose_timing(ev.model_dump(), [dict(anchor=anchor, lead_ms=420)]))


def _make_scheduler():
    physical: list[tuple[int, str, bool]] = []
    clock = [1.0]
    controls = ('q', 'e', 'f', 'j', 'k')
    device = NS(
        verify_reflex=lambda *args: True,
        check=lambda: None,
        reflex_edge=lambda key, down: physical.append((round(clock[0] * 1000), key, down)),
        relinquish_reflex=lambda key: None,
    )
    inputs = NS(dispatched=lambda *args: None, relinquish=lambda held: None, player=None)
    scope = NS(max_ms=None, area=Box(x=0, y=0, width=1280, height=720), controls=list(controls))
    ep = Episode((1280, 720), None, (), frozenset(), set(controls))
    writer = DriveScheduler(device, inputs, 0.0, scope, clock=lambda: clock[0], short=ep.short)

    def tick(ms: int, generation: int = 1) -> None:
        clock[0] = ms / 1000.0
        match = DriveMatch(score=1.0, x=0, y=0, scale=1.0, anchor_score=1.0, generation=generation, offset=None)
        sig = Signal(revision=1, seq=ms, captured=clock[0], arrived=clock[0], since=1.0, streak=2, match=match, controls=())
        writer.tick(sig, 1, Tuning(), lambda: False)

    return NS(episode=ep, short=ep.short, writer=writer, physical=physical, tick=tick)


def _offer(h, plan: GuardPlan, key: str, sample_ms: int, contact_ms: int):
    response = ResponseWindow(**{k: getattr(plan, k) for k in ResponseWindow.model_fields})
    parent = _proposal(ImpactEvidence(key=key, response=response, before=0.9, after=0.8, reaction_ms=18), 400)
    h.short.apply_tactical_guard(plan, frame=sample_ms - 1)
    fc = Forecast(None, sample_ms, sample_ms, contact_ms, 0.91, 1.0, False, source='impact', subject=1, impact_key=key)
    h.short.offer_contact(fc, parent, 1, sample_ms / 1000.0, h.writer.control_epoch)
    assert h.short.appointment and h.short.appointment.plan is plan
    return parent, h.short.appointment.due_ms


def _check_supersession(parent_key: str, parent: TimingProposal, prop: TimingProposal) -> bool:
    before = Study(frame=820, at_ms=820, timing=parent, tested=1, passes=1, candidates=[])
    after = Study(frame=1300, at_ms=1300, timing=prop, tested=1, passes=1, candidates=[])
    reader = MoveClock([])
    reader._subject_scores(1330, 1330, 1, (), [before])
    assert parent_key in reader.proposals
    reader._subject_scores(1330, 1330, 1, (), [before, after])
    return parent_key not in reader.proposals


@pytest.mark.parametrize('tag, opts', [
    ('concurrent', {}),
    ('edge', dict(sample=1130)),
    ('released', dict(sample=1140)),
    ('ordinary', dict(ordinary=True)),
    ('unchanged_at_confirmation', dict(new_guard=False)),
])
@pytest.mark.parametrize('fallback, role', [
    (False, 'other'), (False, 'same'),
    (True, 'other'), (True, 'same'), (True, 'companion'),
])
def test_earlier_independent_trial_reusing_same_key_still_competes_until_released_before_sample(
    tag, opts, fallback, role,
):
    first = 'f' if role == 'other' else ('q' if role == 'companion' else ('k' if fallback else 'j'))
    sample = opts.get('sample', 1080)
    ordinary = opts.get('ordinary', False)
    new_guard = opts.get('new_guard', True)

    h = _make_scheduler()
    begin = GuardPlan(control=first, hold_ms=55, earliest_ms=160, latest_ms=100)
    end = GuardPlan(
        control='j', hold_ms=300, earliest_ms=160, latest_ms=60,
        fallback=GuardFallback(control='k', companion='q', hold_ms=180),
    )
    h.short.publish(1, None, guard=begin, captured_ms=990)
    h.writer.pending = 1, (Drive(view='pan', keys=[first], keys_ms=50) if ordinary else Drive(view='pan', keys=[]))
    h.tick(1000)
    if not ordinary:
        _, due1 = _offer(h, begin, 'a' * 32, 1005, 1200)
        assert due1 == 1070
    h.tick(1060)
    h.tick(1071)
    if sample > 1130:
        h.tick(1130)
    parent, due2 = _offer(h, end, 'b' * 32, sample, 1300)
    assert due2 == 1190
    if sample <= 1130:
        h.tick(1130)
    h.tick(1170)
    if fallback:
        h.short.state_reading = h.writer.control_epoch, 1.18, frozenset({'j'})
    h.tick(1191)
    if new_guard:
        h.short.apply_tactical_guard(GuardPlan(control='e', hold_ms=60, earliest_ms=350, latest_ms=250), frame=1200)
    for ms in (1250, 1300, 1330):
        h.tick(ms)

    loss = Sample(1330, 1330, 1, b'', 0.65, Loss(1300, 1300, 1330, 0.8, 0.65), Motion(), 1)
    h.episode.frames.extend((Sample(900, 900, 1, b'', 0.8, None, Motion(), 1), loss))
    h.episode.ages.append(18)
    assert h.physical == [(e.ms, e.key, e.down) for e in h.episode.edges]

    ev = capture_intervention(h.episode, loss, h.short.guard)
    prop = _proposal(ev, 1010)
    replaced = _check_supersession('b' * 32, parent, prop)
    chosen = end.fallback if fallback else end
    expected_mixed = not ordinary and sample <= 1130

    assert (ev.response.control, ev.response.companion, ev.response.hold_ms) == (chosen.control, chosen.companion, chosen.hold_ms)
    assert (ev.response.latest_ms, ev.response.earliest_ms) == (60, 160)
    assert ev.press_lead_ms == 109 and ev.release_lead_ms is None
    assert ev.predicted_frame == sample and ev.predicted_error_ms == 0 and ev.previous_request_ms == 110
    assert ev.overlap is expected_mixed and bool(ev.parent_key) is (not expected_mixed)
    assert replaced is (not expected_mixed)
    assert prop.finding == ('shared_or_confounded' if expected_mixed else 'overlap_with_drop')


@pytest.mark.parametrize('after', [False, True])
@pytest.mark.parametrize('fallback, role', [
    (False, 'other'), (False, 'same'),
    (True, 'other'), (True, 'same'), (True, 'companion'),
])
def test_confirmation_period_second_independent_trial_reusing_same_or_companion_key_confounds(
    after, fallback, role,
):
    second = 'f' if role == 'other' else ('q' if role == 'companion' else ('k' if fallback else 'j'))

    h = _make_scheduler()
    plan = GuardPlan(
        control='j', hold_ms=126, earliest_ms=126, latest_ms=94,
        fallback=GuardFallback(control='k', companion='q', hold_ms=126),
    )
    h.short.publish(1, None, guard=plan, captured_ms=990)
    h.writer.pending = 1, Drive(view='pan', keys=['e'], keys_ms=50)
    h.tick(1000)
    h.tick(1060)
    parent, due1 = _offer(h, plan, 'b' * 32, 1080, 1300)
    assert due1 == 1190
    if fallback:
        h.short.state_reading = h.writer.control_epoch, 1.18, frozenset({'j'})
    h.tick(1191)
    later = GuardPlan(control=second, hold_ms=300, earliest_ms=160, latest_ms=60)
    _, due2 = _offer(h, later, 'c' * 32, 1220, 1460 if after else 1430)
    assert due2 == (1350 if after else 1320)
    for ms in (1250, 1300, 1318, 1321, 1330):
        h.tick(ms)

    loss = Sample(1330, 1330, 1, b'', 0.65, Loss(1300, 1300, 1330, 0.8, 0.65), Motion(), 1)
    h.episode.frames.extend((Sample(900, 900, 1, b'', 0.8, None, Motion(), 1), loss))
    h.episode.ages.append(18)
    assert h.physical == [(e.ms, e.key, e.down) for e in h.episode.edges]

    ev = capture_intervention(h.episode, loss, h.short.guard)
    prop = _proposal(ev, 1010)
    replaced = _check_supersession('b' * 32, parent, prop)
    chosen = plan.fallback if fallback else plan

    assert (ev.response.control, ev.response.companion, ev.response.hold_ms) == (chosen.control, chosen.companion, 126)
    assert (ev.response.latest_ms, ev.response.earliest_ms) == (94, 126)
    assert ev.press_lead_ms == 109 and ev.release_lead_ms == -18
    assert ev.predicted_frame == 1080 and ev.predicted_error_ms == 0 and ev.previous_request_ms == 110
    assert ev.overlap is (not after) and bool(ev.parent_key) is after and replaced is after
    assert prop.finding == ('overlap_with_drop' if after else 'shared_or_confounded')


def test_same_key_boundaries_far_future_second_trial_multi_beat_consumed_and_carried():
    seg = NS(loss=None, ms=700, segment=1)
    sample = NS(loss=Loss(1300, 1300, 1330, 0.8, 0.65), ms=1330, segment=1)
    guard = GuardPlan(control='j', hold_ms=126, earliest_ms=160, latest_ms=60)
    t_main = dict(
        frame=1080, policy=1, reason='timed_guard', state='finished', move=None,
        control='j', companion=None, hold_ms=126, earliest_ms=160, latest_ms=60,
        sample_ms=1080, predicted_ms=1300, lead_ms=110, impact_key='b' * 32, presses={'j': 1},
    )

    # Far-future second independent timed_guard (predicted_ms=1650 > 240ms away) pressing same key at 1321 still confounds.
    t_far = dict(
        frame=1250, policy=1, reason='timed_guard', state='active', move=None,
        control='j', companion=None, hold_ms=300, earliest_ms=160, latest_ms=60,
        sample_ms=1250, predicted_ms=1650, lead_ms=110, impact_key='c' * 32, presses={'j': 1},
    )
    ep_far = NS(
        frames=[seg, sample],
        edges=[
            Edge(1191, 1, 'j', True, 0, 0, 1080, False, 'reflex:timed_guard'),
            Edge(1318, 1, 'j', False, 0, 0, None, False, 'reflex:timed_guard'),
            Edge(1321, 1, 'j', True, 0, 0, 1250, False, 'reflex:timed_guard'),
        ],
        ages=[18.0], player_trace=None, short=NS(history=[t_main, t_far]),
    )
    ev_far = capture_intervention(ep_far, sample, guard)
    assert ev_far.press_lead_ms == 109 and ev_far.release_lead_ms == -18 and ev_far.predicted_frame == 1080
    assert ev_far.overlap and ev_far.parent_key is None

    # Same-appointment multi-beat (same policy=1, frame=1080) pressing 'j' again at 1321 is NOT a second independent trial.
    ep_multi = NS(
        frames=[seg, sample],
        edges=[
            Edge(1191, 1, 'j', True, 0, 0, 1080, False, 'reflex:timed_guard'),
            Edge(1318, 1, 'j', False, 0, 0, None, False, 'reflex:timed_guard'),
            Edge(1321, 1, 'j', True, 0, 0, 1080, False, 'reflex:timed_guard'),
        ],
        ages=[18.0], player_trace=None, short=NS(history=[t_main]),
    )
    ev_multi = capture_intervention(ep_multi, sample, guard)
    assert ev_multi.press_lead_ms == 109 and ev_multi.release_lead_ms == -18 and not ev_multi.overlap
    assert ev_multi.parent_key == 'b' * 32

    # Earlier timed_guard on same key already consumed by prior drop (confirmed 1150) does NOT confound current trial.
    prior_drop = NS(loss=Loss(1100, 1100, 1150, 0.9, 0.8), ms=1150, segment=1)
    t_consumed = dict(
        frame=1005, policy=1, reason='timed_guard', state='finished', move=None,
        control='j', companion=None, hold_ms=55, earliest_ms=160, latest_ms=100,
        sample_ms=1005, predicted_ms=1200, lead_ms=130, impact_key='a' * 32, presses={'j': 1},
    )
    ep_cons = NS(
        frames=[seg, prior_drop, sample],
        edges=[
            Edge(1071, 1, 'j', True, 0, 0, 1005, False, 'reflex:timed_guard'),
            Edge(1130, 1, 'j', False, 0, 0, None, False, 'reflex:timed_guard'),
            Edge(1191, 1, 'j', True, 0, 0, 1080, False, 'reflex:timed_guard'),
        ],
        ages=[18.0], player_trace=None, short=NS(history=[t_consumed, dict(t_main, state='active')]),
    )
    ev_cons = capture_intervention(ep_cons, sample, guard)
    assert ev_cons.press_lead_ms == 109 and not ev_cons.overlap and ev_cons.parent_key == 'b' * 32

    # Carried-over hold on 'j' covering drop (810..1310) cannot be masked by a post-drop timed_guard on 'j' at 1320.
    ep_carry = NS(
        frames=[seg, prior_drop, sample],
        edges=[
            Edge(810, 1, 'j', True, 0, 0, None, False, 'chunk'),
            Edge(1310, 1, 'j', False, 0, 0, None, False, 'chunk'),
            Edge(1320, 1, 'j', True, 0, 0, 1080, False, 'reflex:timed_guard'),
        ],
        ages=[18.0], player_trace=None, short=NS(history=[dict(t_main, state='active')]),
    )
    ev_carry = capture_intervention(ep_carry, sample, guard)
    assert ev_carry.press_lead_ms == 490 and ev_carry.release_lead_ms == -10 and ev_carry.overlap
    assert ev_carry.predicted_frame is None and ev_carry.parent_key is None
