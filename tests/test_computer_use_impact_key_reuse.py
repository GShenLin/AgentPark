"""Portable regressions for independent ordinary actions reusing guard keys and carried-over companion holds."""
from types import SimpleNamespace as NS

import pytest

from src.computer_use.fast_actor.learning.impact_evidence import capture_intervention
from src.computer_use.fast_actor.learning.recording import Episode
from src.computer_use.fast_actor.learning.recording_types import Edge, Sample
from src.computer_use.realtime.action_space import ActionChunk, ChunkAction
from src.computer_use.realtime.drive import DriveScheduler
from src.computer_use.realtime.drive_contracts import Drive, DriveMatch
from src.computer_use.realtime.impact import ImpactEvidence, ResponseWindow, TimingProposal
from src.computer_use.realtime.move_clock import Forecast, GuardFallback, GuardPlan, MoveClock
from src.computer_use.realtime.move_playbook import CounterBeat, MoveCounter
from src.computer_use.realtime.phase_match import Study
from src.computer_use.realtime.policy import Box, Signal, Tuning
from src.computer_use.realtime.replay_kernel import propose_timing
from src.computer_use.realtime.resource_signal import Loss
from src.computer_use.realtime.trajectory import Motion

PARENT = 'b' * 32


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

    return NS(episode=ep, short=ep.short, writer=writer, physical=physical, clock=clock, tick=tick)


def _start(guard: GuardPlan, drive: Drive):
    h = _make_scheduler()
    h.short.publish(1, None, guard=guard, captured_ms=990)
    h.episode.frames.append(Sample(900, 900, 1, b'', 0.9, None, Motion(), 1))
    h.writer.pending = 1, drive
    h.tick(1000)
    return h


def _offer(h, plan: GuardPlan, key: str, sample_ms: int, contact_ms: int):
    response = ResponseWindow(**{k: getattr(plan, k) for k in ResponseWindow.model_fields})
    parent = _proposal(ImpactEvidence(key=key, response=response, before=0.9, after=0.8, reaction_ms=18), 400)
    h.short.apply_tactical_guard(plan, frame=sample_ms - 1)
    fc = Forecast(None, sample_ms, sample_ms, contact_ms, 0.91, 1.0, False, source='impact', subject=1, impact_key=key)
    h.short.offer_contact(fc, parent, 1, sample_ms / 1000.0, h.writer.control_epoch)
    return parent, h.short.appointment.due_ms


def _assert_outcome(h, parent, *, mixed: bool, expected_finding: str, desc=None):
    ep = h.episode
    loss = Sample(1330, 1330, ep.short.generation, b'', 0.65, Loss(1300, 1300, 1330, 0.8, 0.65), Motion(), 1)
    ep.frames.append(loss)
    ep.ages.append(18)
    assert h.physical == [(e.ms, e.key, e.down) for e in ep.edges]
    trial, = ep.short.history
    ev = capture_intervention(ep, loss, ep.short.guard)
    prop = _proposal(ev, 1010)
    child = Study(frame=1300, at_ms=1300, timing=prop, tested=1, passes=1, candidates=[])
    removed = False
    if parent is not None:
        p = Study(frame=820, at_ms=820, timing=parent, tested=1, passes=1, candidates=[])
        reader = MoveClock([])
        reader._subject_scores(1330, 1330, 1, (), [p])
        assert PARENT in reader.proposals
        reader._subject_scores(1330, 1330, 1, (), [p, child])
        removed = PARENT not in reader.proposals
        assert removed == (child.superseded_parent() == PARENT)
    assert ev.overlap is mixed
    assert ev.parent_key == (PARENT if (not mixed and parent is not None) else None)
    assert removed is bool(not mixed and parent is not None)
    assert prop.finding == expected_finding
    if desc is not None:
        assert (ev.press_lead_ms, ev.release_lead_ms, ev.predicted_frame) == desc
        assert ev.previous_request_ms == trial['lead_ms']
        assert ev.predicted_error_ms == 1300 - trial['predicted_ms']
        for field in ('control', 'companion', 'hold_ms', 'earliest_ms', 'latest_ms'):
            assert getattr(ev.response, field) == trial.get(field)


@pytest.mark.parametrize('period', ['before_drop', 'confirmation'])
@pytest.mark.parametrize('source', ['keys', 'chunk'])
@pytest.mark.parametrize('mode, role', [
    ('single', 'idle'), ('single', 'other'), ('single', 'primary'),
    ('chord', 'idle'), ('chord', 'other'), ('chord', 'primary'), ('chord', 'companion'),
    ('fallback', 'idle'), ('fallback', 'other'), ('fallback', 'primary'), ('fallback', 'companion'),
])
def test_independent_ordinary_action_reusing_guard_primary_or_companion_confounds(period, source, mode, role):
    chord = mode == 'chord'
    fallback = mode == 'fallback'
    cover = period == 'confirmation'
    start_ms, up, ordinary_ms = (1191, 1318, 1321) if cover else (1071, 1130, 1191)
    hold, early, late = (126, 126, 94) if cover else (55, 160, 100)
    control = 'k' if fallback else 'j'
    key = dict(other='f', primary=control, companion='q', idle=None)[role]
    guard = GuardPlan(
        control='j', companion='q' if chord else None, hold_ms=hold, earliest_ms=early, latest_ms=late,
        fallback=GuardFallback(control='k', companion='q', hold_ms=hold) if fallback else None,
    )
    chunk = ActionChunk(steps=[ChunkAction(control=key, at_ms=ordinary_ms - 1001, duration_ms=270)]) if (source == 'chunk' and key) else None
    h = _start(guard, Drive(view='pan', keys=[], chunk=chunk))
    if cover:
        h.tick(1060)
    sample = 1080 if cover else 1005
    parent, due = _offer(h, guard, PARENT, sample, 1300 if cover else 1200)
    assert due == start_ms - 1
    if not cover:
        h.tick(1060)
    if fallback:
        h.short.state_reading = h.writer.control_epoch, (start_ms - 10) / 1000.0, frozenset({'j'})
    h.tick(start_ms)
    if cover:
        h.tick(1250)
        h.tick(1300)
    h.tick(up)
    if source == 'keys':
        h.short.publish(2, None, guard=guard, captured_ms=ordinary_ms - 1)
        h.writer.pending = 2, Drive(view='pan', keys=[key] if key else [], keys_ms=300 if key else None)
    for ms in sorted({ordinary_ms, 1330} | (set() if cover else {1250, 1300})):
        h.tick(ms, h.short.generation)
    finding = 'shared_or_confounded' if key else ('overlap_with_drop' if cover else 'released_early')
    _assert_outcome(h, parent, mixed=bool(key), expected_finding=finding, desc=(1300 - start_ms, 1300 - up, sample))


@pytest.mark.parametrize('case', ['consumed', 'guard_at_confirmation', 'released'])
@pytest.mark.parametrize('role', ['other', 'primary', 'companion'])
def test_earlier_hold_covering_drop_on_companion_or_primary_blocks_late_supersession(case, role):
    key = dict(other='f', primary='j', companion='q')[role]
    prior = case in ('consumed', 'released')
    up = 1290 if case == 'released' else 1310
    guard = GuardPlan(control='j', companion='q', hold_ms=210, earliest_ms=160, latest_ms=60)
    h = _start(guard, Drive(view='pan', keys=[key], keys_ms=up - 1005))
    h.tick(1040)
    h.tick(1070)
    if prior:
        h.episode.frames.append(Sample(1070, 1070, 1, b'', 0.8, Loss(1040, 1040, 1070, 0.9, 0.8), Motion(), 1))
        h.short.confirm_loss(1040, 1, 1.07, h.writer.control_epoch, sample_ms=1040)
    parent, due = _offer(h, guard, PARENT, 1080, 1430)
    assert due == 1320
    for ms in sorted({1150, 1230, up, 1300, 1321}):
        h.tick(ms)
    if case == 'guard_at_confirmation':
        h.short.apply_tactical_guard(GuardPlan(control=key, hold_ms=90, earliest_ms=160, latest_ms=60), frame=1325)
    h.tick(1330)
    mixed = up >= 1300
    desc = None if (role == 'primary' and case == 'consumed') else (-21, None, 1080)
    _assert_outcome(h, parent, mixed=mixed, expected_finding='shared_or_confounded' if mixed else 'late', desc=desc)


@pytest.mark.parametrize('again', ['j', 'q'])
def test_same_appointment_second_beat_reusing_primary_or_companion_stays_clean(again):
    guard = GuardPlan(control='j', companion='q', hold_ms=126, earliest_ms=126, latest_ms=94)
    h = _start(guard, Drive(view='pan', keys=[]))
    h.tick(1060)
    scheduled = MoveCounter(
        beats=[CounterBeat(control='j', companion='q', hold_ms=126), CounterBeat(control=again, at_ms=129, hold_ms=90)],
        earliest_ms=126, latest_ms=94, authorized=True,
    )
    move = NS(number=7, counter=scheduled, experiment=lambda plan, **kw: 110)
    h.short.offer_contact(Forecast(7, 1080, 1080, 1300, 0.91, 1.0, True), move, 1, 1.08, h.writer.control_epoch)
    for ms in (1191, 1250, 1300, 1318, 1321, 1330):
        h.tick(ms)
    _assert_outcome(h, None, mixed=False, expected_finding='overlap_with_drop', desc=(109, -18, 1080))


def test_split_chord_own_companion_crossing_drop_and_r177_pattern_stay_clean_late():
    guard = GuardPlan(control='j', companion='q', hold_ms=210, earliest_ms=160, latest_ms=60)
    h = _start(guard, Drive(view='pan', keys=[]))
    h.tick(1060)
    parent, due = _offer(h, guard, PARENT, 1080, 1400)
    assert due == 1290
    send = h.writer.device.reflex_edge

    def simulate_delay(key, down):
        if down and key == 'j':
            h.clock[0] += 0.010
        send(key, down)

    h.writer.device.reflex_edge = simulate_delay
    for ms in (1200, 1291, 1320, 1330):
        h.tick(ms)
    assert h.physical == [(1291, 'q', True), (1301, 'j', True)]
    _assert_outcome(h, parent, mixed=False, expected_finding='late', desc=(-1, None, 1080))

    # Same-trial split chord modeled on r177 f5286 (companion shift at 93117, drop 93127, primary d at 93128).
    seg = NS(loss=None, ms=91094, segment=30)
    sample = NS(loss=Loss(5286, 93127, 93194, 0.8, 0.7), ms=93194, segment=30)
    trial = dict(
        frame=5270, policy=43, reason='timed_guard', state='active', move=81,
        control='d', companion='shift', hold_ms=260, earliest_ms=200, latest_ms=50,
        sample_ms=92843, predicted_ms=93225, lead_ms=119, impact_key=PARENT, presses={'shift': 1, 'd': 1},
    )
    ep = NS(
        frames=[seg, sample],
        edges=[
            Edge(92800, 43, 'shift', True, 0, 0, None, False, 'keys'),
            Edge(92992, 43, 'shift', False, 0, 0, None, False, 'keys'),
            Edge(93117, 43, 'shift', True, 0, 0, 5270, False, 'reflex:timed_guard'),
            Edge(93128, 43, 'd', True, 0, 0, 5270, False, 'reflex:timed_guard'),
        ],
        ages=[18.0], player_trace=None, short=NS(history=[trial]),
    )
    ev = capture_intervention(ep, sample, GuardPlan(control='ctrl', hold_ms=300, earliest_ms=200, latest_ms=50))
    assert ev.response == ResponseWindow(control='d', companion='shift', hold_ms=260, earliest_ms=200, latest_ms=50)
    assert ev.press_lead_ms == -1 and not ev.overlap and ev.parent_key == PARENT
    assert _proposal(ev, 5270).finding == 'late'
