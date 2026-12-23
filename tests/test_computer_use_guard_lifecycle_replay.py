"""Portable fixed-fixture replay and real-DriveScheduler regressions for guard lifecycle receipts."""
from __future__ import annotations

from threading import Event
from time import monotonic
from types import SimpleNamespace as NS

import pytest

from src.computer_use.contracts import ControlBusy
from src.computer_use.fast_actor.learning.input_audit import audit_windows, guard_coverage
from src.computer_use.fast_actor.learning.receipt import short_advice
from src.computer_use.fast_actor.learning.recording import Episode
from src.computer_use.fast_actor.learning.recording_types import Sample
from src.computer_use.fast_actor.learning.tactics import Proposal, TacticalActor
from src.computer_use.realtime.action_space import ActionChunk, ChunkAction
from src.computer_use.realtime.chunk_runner import ChunkRunner
from src.computer_use.realtime.cooperation import CooperativePlay
from src.computer_use.realtime.drive import DriveScheduler
from src.computer_use.realtime.drive_contracts import Drive, DriveMatch
from src.computer_use.realtime.horizon_contracts import APPOINTMENT_LIFECYCLES, CANCEL_REASONS
from src.computer_use.realtime.move_clock import Forecast, GuardFallback, GuardPlan
from src.computer_use.realtime.move_playbook import CounterBeat, CounterFallback, MoveCounter
from src.computer_use.realtime.policy import Box, Signal, Tuning
from src.computer_use.realtime.short_horizon import ShortHorizon
from src.computer_use.realtime.trajectory import Motion


class _FixedMove:
    def __init__(self, number: int, lead_ms: int, counter=None):
        self.number = number
        self.counter = counter
        self._fixed_lead = lead_ms

    def experiment(self, plan, *, available_ms=2000, pending=()):
        return self._fixed_lead


def _guard(control: str = 'mouse_right', *, companion: str | None = None,
           hold_ms: int = 240, earliest_ms: int = 300, latest_ms: int = 40,
           interrupt: bool = False, fallback: GuardFallback | None = None) -> GuardPlan:
    return GuardPlan(
        control=control, companion=companion, hold_ms=hold_ms,
        earliest_ms=earliest_ms, latest_ms=latest_ms, interrupt=interrupt, fallback=fallback,
    )


def _signal(seq: int, generation: int, captured: float):
    return NS(seq=seq, captured=captured, match=NS(generation=generation, resources=()))


def _make_live_harness(*, controls=('j', 'q', 'k', 'f', 'e'), with_partner=True):
    clock = [1.0]
    physical: list[tuple[int, str, bool]] = []
    player_held: set[str] = set()
    busy_keys: set[str] = set()

    def _edge(key: str, down: bool):
        if down and key in busy_keys:
            raise ControlBusy(f'{key} busy')
        physical.append((round(1000 * clock[0]), key, down))

    device = NS(verify_reflex=lambda *args: True, check=lambda: None, reflex_edge=_edge,
                relinquish_reflex=lambda key: None, relative=lambda dx, dy: None)
    inputs = NS(
        dispatched=lambda *args: None,
        relinquish=lambda held: None,
        player=NS(shared_state=lambda: (0, frozenset(player_held))) if with_partner else None,
    )
    scope = NS(max_ms=None, area=Box(x=0, y=0, width=1280, height=720), controls=list(controls))
    episode = Episode((1280, 720), None, (), frozenset(), set(controls))
    writer = DriveScheduler(device, inputs, 0.0, scope, clock=lambda: clock[0], short=episode.short)
    if with_partner and writer.partner is None:
        writer.partner = CooperativePlay(inputs, controls)

    def tick(ms: int, generation: int = 1):
        clock[0] = ms / 1000.0
        match = DriveMatch(score=1.0, x=0, y=0, scale=1.0, anchor_score=1.0, generation=generation, offset=None)
        sig = Signal(revision=1, seq=ms, captured=clock[0], arrived=clock[0], since=1.0, streak=2,
                     match=match, controls=())
        writer.tick(sig, 1, Tuning(), lambda: False)

    return NS(clock=clock, physical=physical, player=player_held, busy_keys=busy_keys,
              episode=episode, writer=writer, tick=tick)


def test_portable_fixed_fixture_replay_of_replacement_cancel_busy_and_execution():
    """De-sensitized, portable fixed-fixture replay matching the r167 timeline without external files."""
    short = ShortHorizon(frozenset(), ('mouse_right', 'shift', 'd', 'f', 'ctrl'), lambda *a, **kw: None)
    epoch = Event()
    chunks = ChunkRunner()

    # Policy 57: f7101 (due 122993) replaced by f7104 (due 122618), then P58 published before f7106 (122426).
    short.publish(57, None, guard=_guard('shift', companion='d', hold_ms=220, earliest_ms=240, latest_ms=40, interrupt=True))
    short.offer_contact(Forecast(1, 7101, 122343, 123091, 0.6, 1.0, True), _FixedMove(1, 98), 57, 122.343, epoch)
    short.offer_contact(Forecast(89, 7104, 122393, 122743, 0.7, 1.0, True), _FixedMove(89, 125), 57, 122.393, epoch)
    short.publish(58, None, guard=_guard('shift', companion='d', hold_ms=220, earliest_ms=240, latest_ms=40), captured_ms=122420)

    # Policy 59 -> 60: f7335 (due 126982) pending at f7350, cancelled when P60 (mouse_right) publishes.
    short.publish(59, None, guard=_guard('shift', companion='d', hold_ms=220, earliest_ms=240, latest_ms=80, interrupt=True))
    short.offer_contact(Forecast(2, 7335, 126411, 127193, 0.6, 1.0, True), _FixedMove(2, 211), 59, 126.411, epoch)
    assert short.appointment is not None and short.appointment.due_ms == 126982
    short.publish(60, None, guard=_guard('mouse_right', hold_ms=260, earliest_ms=200, latest_ms=50), captured_ms=126705)

    # Policy 60: f7398 replaced by f7403 (busy); f7452 cancelled by P61 guard=None.
    short.offer_contact(Forecast(3, 7398, 127544, 128327, 0.6, 1.0, True), _FixedMove(3, 125), 60, 127.544, epoch)
    short.offer_contact(Forecast(4, 7403, 127627, 128245, 0.7, 1.0, True), _FixedMove(4, 125), 60, 127.627, epoch)
    cue_ev = dict(frame=7405, policy=60, reason='cue', state='active', presses={})
    assert chunks.trigger_reflex(ActionChunk(steps=[ChunkAction(control='d', duration_ms=500)]), 'cue', 128.050, cooldown_ms=0, event=cue_ev)
    due_7403 = short.appointment.due
    short.select(_signal(7415, 60, due_7403), epoch, chunks, due_7403, 0.1)
    chunks.take_over(7405)

    short.offer_contact(Forecast(5, 7452, 128442, 128761, 0.6, 1.0, True), _FixedMove(5, 125), 60, 128.442, epoch)
    short.publish(61, None, guard=None, captured_ms=128570, combat_active=False)

    # Policy 62: f7742 executes & presses; f7794 cancelled when P63 defers guard (guard=None).
    short.publish(62, None, guard=_guard('mouse_right', hold_ms=260, earliest_ms=200, latest_ms=50))
    short.offer_contact(Forecast(6, 7742, 133794, 134577, 0.7, 1.0, True), _FixedMove(6, 125), 62, 133.794, epoch)
    due_7742 = short.appointment.due
    short.select(_signal(7775, 62, due_7742), epoch, chunks, due_7742, 0.1)
    chunks.active_controls(due_7742)
    chunks.record_press('mouse_right', origin=f'reflex:{chunks.reflex.reason}', reflex=chunks.reflex)
    chunks.active_controls(due_7742 + 0.30)

    short.offer_contact(Forecast(7, 7794, 134710, 135494, 0.6, 1.0, True), _FixedMove(7, 88), 62, 134.710, epoch)
    short.publish(63, None, guard=None, captured_ms=134990, combat_active=False)

    by_frame = {o['frame']: o for o in short.guard_journal.opportunity_snapshot()}
    assert by_frame[7101]['lifecycle'] == 'replaced' and by_frame[7101]['replaced_by']['frame'] == 7104
    assert by_frame[7104]['replaces']['frame'] == 7101 and by_frame[7104]['lifecycle'] == 'cancelled'
    assert by_frame[7104]['cancelled_by'] == {'policy': 58, 'captured_ms': 122420, 'next_guard_control': 'shift'}
    assert by_frame[7335]['lifecycle'] == 'cancelled' and by_frame[7335]['cancelled_by']['next_guard_control'] == 'mouse_right'
    assert by_frame[7398]['lifecycle'] == 'replaced' and by_frame[7403]['lifecycle'] == 'dispatch_rejected'
    assert by_frame[7452]['lifecycle'] == 'cancelled' and by_frame[7452]['cancelled_by']['next_guard_control'] is None
    assert by_frame[7742]['lifecycle'] == 'executed' and by_frame[7742]['pressed'] is True
    assert by_frame[7794]['lifecycle'] == 'cancelled' and by_frame[7794]['cancelled_by']['next_guard_control'] is None

    trials = short.guard_journal.snapshot(short.history, 0, 99999)
    assert [(t['frame'], t['state'], bool(t['presses'])) for t in trials] == [(7403, 'busy', False), (7742, 'finished', True)]
    summary = short.guard_journal.lifecycle_summary()
    assert summary == {
        'offered': 8, 'scheduled': 8, 'pressed': 1,
        'lifecycles': {'replaced': 2, 'cancelled': 4, 'dispatch_rejected': 1, 'executed': 1},
        'cancel_reasons': {'replaced_earlier_due': 2, 'policy_published': 4},
        'trial_states': {'busy': 1, 'finished': 1},
    }
    assert set(summary['lifecycles']).issubset(APPOINTMENT_LIFECYCLES)
    assert set(summary['cancel_reasons']).issubset(CANCEL_REASONS)


@pytest.mark.parametrize('case,expected_lifecycle,expected_pressed,expected_cov,expected_advice', [
    ('normal', 'executed', True, 1, ['from-1000']),
    ('primary_yielded', 'dispatched_unpressed', False, 0, []),
    ('primary_occupied', 'dispatched_unpressed', False, 0, []),
    ('companion_yielded', 'executed', True, 1, []),
    ('all_yielded', 'dispatched_unpressed', False, 0, []),
    ('fallback', 'executed', True, 1, ['from-1000']),
    ('fallback_yielded', 'dispatched_unpressed', False, 0, []),
    ('multi_second_only', 'executed', True, 1, []),
    ('multi_fallback_yielded', 'dispatched_unpressed', False, 0, []),
    ('plan_changed', 'executed', True, 1, ['from-1000']),
])
def test_real_scheduler_companion_yield_fallback_multi_and_actor_frame_parity(
    case, expected_lifecycle, expected_pressed, expected_cov, expected_advice,
):
    """Real DriveScheduler + Episode + guard_coverage + short_advice parity across primary/companion/fallback/multi-beat."""
    h = _make_live_harness()
    sh = h.episode.short
    g = _guard('j', companion='q', hold_ms=130, earliest_ms=260, latest_ms=60, interrupt=True,
               fallback=GuardFallback(control='k', companion='f', hold_ms=90))
    sh.publish(1, None, guard=g, captured_ms=987)
    h.writer.pending = (1, Drive(view='pan', keys=[]))
    h.tick(1000)
    sh.apply_tactical_guard(g, frame=1000)

    counter = None
    if case.startswith('multi'):
        counter = MoveCounter(
            beats=[CounterBeat(control='j', companion='q', hold_ms=70),
                   CounterBeat(control='e', at_ms=100, hold_ms=65)],
            earliest_ms=270, latest_ms=40, authorized=True,
            fallback=CounterFallback(control='k', companion='e', hold_ms=85),
        )
    sh.offer_contact(Forecast(7, 1010, 1010, 1260, 0.9, 1.0, True), _FixedMove(7, 120, counter), 1, 1.01, h.writer.control_epoch)

    if case == 'plan_changed':
        sh.apply_tactical_guard(_guard('f', hold_ms=90, earliest_ms=200, latest_ms=40), frame=1020)
    if case in ('primary_yielded', 'multi_second_only', 'all_yielded'):
        h.player.add('j')
    if case in ('companion_yielded', 'multi_second_only', 'all_yielded'):
        h.player.add('q')
    if case == 'primary_occupied':
        h.busy_keys.add('j')
    if 'fallback' in case:
        sh.state_reading = (h.writer.control_epoch, 1.145, frozenset({'j'}))
        if case.endswith('_yielded'):
            h.player.add('k')

    h.episode.frames.extend(Sample(n, n, 1, b'', None, None, Motion(), 0) for n in (1000, 1010, 1100, 1150, 1260, 1330, 1360))
    h.tick(1150)
    for t in (1160, 1190, 1240, 1260, 1310, 1330, 1360):
        h.tick(t)

    clip = h.episode.clip()
    oc = clip.opportunities[0]
    trial = clip.trials[0]
    cov = guard_coverage(clip, audit_windows(clip)[0])
    advice = short_advice({
        'timing_choices': [dict(frame=k, advice_source=f'from-{k}', status='armed', used_note=True, applied_frame=k) for k in (1000, 1020)],
        'trials': clip.trials,
    })

    # Verify pressed/lifecycle parity with guard_coverage AND simulated physical down edges.
    assert oc['lifecycle'] == expected_lifecycle
    assert oc['pressed'] is expected_pressed
    assert cov['trials_with_press'] == expected_cov
    expected_actor = None if case.startswith('multi') else 1000
    assert oc['actor_frame'] == expected_actor and trial['actor_frame'] == expected_actor
    assert advice['short_dispatched'] == expected_advice
    assert trial['earliest_ms'] == (270 if case.startswith('multi') else 260)
    assert trial['latest_ms'] == (40 if case.startswith('multi') else 60)

    down_keys = {k for _, k, down in h.physical if down}
    assert set(trial['presses']) == down_keys
    if case in ('primary_yielded', 'primary_occupied'):
        assert trial['presses'] == {'q': 1}
        assert trial['yielded'] == {'j': 'player_overlap' if case == 'primary_yielded' else 'occupied'}
    elif case == 'fallback_yielded':
        assert trial['presses'] == {'f': 1} and trial['yielded'] == {'k': 'player_overlap'}
    elif case == 'multi_fallback_yielded':
        assert trial['presses'] == {'e': 1} and trial['yielded'] == {'k': 'player_overlap'}


@pytest.mark.parametrize('use_fallback,explicit_none_source', [
    (False, False),
    (True, False),
    (False, True),
])
def test_real_scheduler_trial_event_preserves_original_plan_window_and_actor_frame(use_fallback, explicit_none_source):
    """Real DriveScheduler: tactical swap before/after dispatch preserves earliest_ms/latest_ms and frozen actor_frame (even None)."""
    h = _make_live_harness(controls=('x', 'v', 'd', 'ctrl'), with_partner=False)
    short = h.episode.short
    fallback = GuardFallback(control='v', companion='d', hold_ms=180) if use_fallback else None
    original_plan = _guard('x', companion=None, hold_ms=300, earliest_ms=160, latest_ms=60, fallback=fallback)
    swapped_before = _guard('ctrl', companion='d', hold_ms=60, earliest_ms=350, latest_ms=250)
    republished_after = _guard('ctrl', companion=None, hold_ms=90, earliest_ms=420, latest_ms=310)

    short.publish(1, None, guard=original_plan, captured_ms=990)
    h.writer.pending = (1, Drive(view='pan', keys=[]))
    h.tick(1000, 1)
    if not explicit_none_source:
        short.apply_tactical_guard(original_plan, frame=1000)
    assert short.guard_source == (None if explicit_none_source else 1000)

    short.offer_contact(Forecast(1, 1040, 1040, 1300, 0.91, 1.0, True), _FixedMove(1, 110), 1, 1.04, h.writer.control_epoch)
    assert short.appointment is not None and short.appointment.lead == 110

    # Swap tactical plan BEFORE dispatch (sets guard_source=1020 and new window/hold).
    short.apply_tactical_guard(swapped_before, frame=1020)
    assert short.guard == swapped_before and short.guard_source == 1020
    if use_fallback:
        short.state_reading = (h.writer.control_epoch, 1.18, frozenset({'x'}))

    h.tick(1191, 1)
    assert h.physical and h.physical[0][0] == 1191

    short.publish(2, None, guard=republished_after, captured_ms=1200)
    h.writer.pending = (2, Drive(view='pan', keys=[]))
    h.tick(1230, 2)
    h.tick(1520, 2)

    trial = short.history[-1]
    expected_actor = None if explicit_none_source else 1000
    assert trial['reason'] == 'timed_guard' and trial['lead_ms'] == 110
    assert trial['actor_frame'] == expected_actor
    assert trial['earliest_ms'] == 160 and type(trial['earliest_ms']) is int
    assert trial['latest_ms'] == 60 and type(trial['latest_ms']) is int
    if use_fallback:
        assert trial.get('used_fallback') is True
        assert (trial['control'], trial['companion'], trial['hold_ms']) == ('v', 'd', 180)
        assert {k for _, k, down in h.physical if down} == {'v', 'd'}
    else:
        assert not trial.get('used_fallback')
        assert (trial['control'], trial['companion'], trial['hold_ms']) == ('x', None, 300)
        assert {k for _, k, down in h.physical if down} == {'x'}

    snapped = short.guard_journal.snapshot(short.history, 0, 2000)
    assert len(snapped) == 1
    assert snapped[0]['earliest_ms'] == 160 and snapped[0]['latest_ms'] == 60
    assert snapped[0]['actor_frame'] == expected_actor


@pytest.mark.parametrize('case,expected_source,expected_actor,expected_reported,expected_pressed', [
    ('guard', 'guard', 1000, ['note-A'], True),
    ('guard_fallback', 'guard', 1000, ['note-A'], True),
    ('guard_companion_only', 'guard', 1000, [], False),
    ('counter_proposed', 'guard', 1000, ['note-A'], True),
    ('counter', 'per_move', None, [], True),
    ('counter_fallback', 'per_move', None, [], True),
    ('counter_two', 'per_move', None, [], True),
    ('counter_identical', 'per_move', None, [], True),
])
def test_per_move_counter_never_borrows_tactical_actor_frame_or_short_advice_credit(
    case, expected_source, expected_actor, expected_reported, expected_pressed,
):
    """Real TacticalActor.apply + ShortHorizon + DriveScheduler + Episode.clip + short_advice plan-source ownership."""
    h = _make_live_harness()
    ep, sh = h.episode, h.episode.short
    sh.publish(1, None, allow_experiment=True, combat_active=True)
    h.writer.pending = (1, Drive(view='pan', keys=[]))
    h.tick(1000)
    epoch = h.writer.control_epoch

    plan = _guard('j', companion='q', hold_ms=100, earliest_ms=260, latest_ms=60,
                  fallback=GuardFallback(control='k', companion='f', hold_ms=90))
    actor = TacticalActor(None, None, None, None)
    proposal = dict(status='ready', frame=1000, advice_source='note-A', used_note=True,
                    plan=plan.model_dump(), recall=[])
    actor.proposal = Proposal(epoch, monotonic(), 1, plan, proposal, None)
    actor.apply(sh, epoch, 1, 1004)
    assert proposal['status'] == 'armed' and sh.guard_source == 1000

    custom = None
    if case.startswith('counter'):
        beats = [CounterBeat(control='e', hold_ms=80)]
        if case == 'counter_identical':
            beats = [CounterBeat(control='j', companion='q', hold_ms=100)]
        elif case == 'counter_two':
            beats.append(CounterBeat(control='f', at_ms=110, hold_ms=80))
        custom = MoveCounter(beats=beats, authorized=(case != 'counter_proposed'),
                             earliest_ms=220, latest_ms=55,
                             fallback=CounterFallback(control='k', companion='f', hold_ms=90))
    sh.offer_contact(Forecast(7, 1010, 1010, 1260, 0.9, 1.0, True), _FixedMove(7, 120, custom), 1, 1.01, epoch)
    assert sh.appointment is not None and sh.appointment.actor_frame == expected_actor

    if case.endswith('fallback'):
        sh.state_reading = (epoch, 1.145, frozenset({'j', 'e'}))
    if case == 'guard_companion_only':
        h.player.add('j')
    ep.frames.extend(Sample(n, n, 1, b'', None, None, Motion(), 0) for n in (1000, 1010, 1150, 1360))
    for ms in (1150, 1160, 1210, 1240, 1250, 1260, 1290, 1340, 1360):
        h.tick(ms)

    clip = ep.clip()
    offer, = clip.opportunities
    trial, = clip.trials
    advice = short_advice(dict(timing_choices=[proposal], trials=list(clip.trials)))

    assert offer['plan_source'] == expected_source
    assert offer['actor_frame'] == expected_actor and trial['actor_frame'] == expected_actor
    assert offer['pressed'] is expected_pressed
    assert trial.get('per_move_counter', False) is (expected_source == 'per_move')
    assert trial.get('used_fallback', False) is case.endswith('fallback')
    assert trial['presses'] == {k: 1 for _, k, down in h.physical if down}
    assert advice['short_dispatched'] == expected_reported
    if expected_source == 'per_move':
        assert advice['short_evidence'][0]['presses'] == 0 and advice['short_evidence'][0]['trial_frames'] == []
