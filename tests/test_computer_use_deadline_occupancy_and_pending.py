"""Independent offline regressions for overdue occupancy cleanup, late preflight refusal, and beat-0 pending filtering."""
from __future__ import annotations

from types import SimpleNamespace as NS

import pytest

from src.computer_use.contracts import ControlBusy
from src.computer_use.realtime.action_space import ActionChunk, ChunkAction
from src.computer_use.realtime.drive import Drive, DriveMatch, DriveScheduler
from src.computer_use.realtime.horizon_contracts import trial_first_primary_pressed, trial_primary_pressed
from src.computer_use.realtime.impact import ImpactEvidence, ResponseWindow, TimingProposal
from src.computer_use.realtime.interception import Intercept
from src.computer_use.realtime.move_clock import Forecast, GuardFallback, GuardPlan, Move, Prefix
from src.computer_use.realtime.move_playbook import CounterBeat, MoveCounter
from src.computer_use.realtime.policy import Box, Signal, Tuning
from src.computer_use.realtime.short_horizon import ShortHorizon
from src.computer_use.realtime.trajectory import Motion, Movement


AREA = Box(x=0, y=0, width=24, height=24)


def _chunk(key: str, duration_ms: int = 50) -> ActionChunk:
    return ActionChunk(steps=[ChunkAction(control=key, duration_ms=duration_ms)], preempt_movement=True)


def _run_boundary(mode: str, *, multi: bool = False, at: int = 1101, companion: str | None = 'd',
                  follow: bool = False, slack: int = 2, exact: bool = False):
    now_ms = [890]
    clock = lambda: now_ms[0] / 1000
    edges: list[tuple[int, str, bool, str]] = []
    transfers: list[tuple[int, str]] = []
    player: set[str] = set()

    def verify(key, *_):
        if key == 'k' and now_ms[0] == 1098 and mode in ('verify', 'refused', 'transfer'):
            now_ms[0] = at
            if mode == 'transfer':
                player.add('d')
            return mode == 'verify'
        return True

    def send(key, down):
        owner = writer.chunks.reflex.reason if writer.chunks.reflex else 'base'
        if now_ms[0] == 1098 and key == 'k' and mode == 'device_busy' and down:
            now_ms[0] = at
            raise ControlBusy('simulated busy')
        edges.append((now_ms[0], key, down, owner))
        if now_ms[0] == 1098 and key == 'k' and ((mode == 'slow_up' and not down) or (mode == 'slow_down' and down)):
            now_ms[0] = at

    device = NS(verify_reflex=verify, check=lambda: None, reflex_edge=send,
                relinquish_reflex=lambda k: transfers.append((now_ms[0], k)))
    inputs = NS(player=NS(shared_state=lambda: (0, frozenset(player))),
                dispatched=lambda *_: None, relinquish=lambda *_: None)
    scope = NS(max_ms=None, area=AREA, controls=['k', 'd', 'j', 'e', 'r'])
    short = ShortHorizon(frozenset(), scope.controls, lambda *_, **kw: None)
    writer = DriveScheduler(device, inputs, 0.0, scope, clock=clock, short=short)
    guard = GuardPlan(control='k', companion=companion, hold_ms=90, earliest_ms=180, latest_ms=67 - slack)
    intercept = Intercept(x=0.5, y=0.5, radius=0.1, response=_chunk('e', 40), after_clear=_chunk('j')) if follow else None
    short.publish(3, None, guard=guard, intercept=intercept)
    writer.pending = (3, Drive(view='pan', keys=[], chunk=_chunk('k', 320) if mode in ('retrigger', 'slow_up') else None))

    def tick(ms: int, seq: int | None = None):
        now_ms[0] = ms
        match = DriveMatch(score=1.0, x=0, y=0, scale=1.0, anchor_score=1.0, generation=3, offset=None)
        cap = (seq or ms) / 1000
        sig = Signal(revision=1, seq=seq or ms, captured=cap, arrived=cap,
                     since=0.89, streak=2, match=match, controls=())
        writer.tick(sig, 1, Tuning(), lambda: False)

    def observe(ms: int, x: float | None = None):
        now_ms[0] = max(now_ms[0], ms)
        tracks = (Movement(1, ms - 870, x, 0.5, 1.0, 0.0, 20, 1.0),) if x is not None else ()
        sample = NS(frame=ms, ms=ms, policy=3, motion=Motion((0.0, 0.0, 1.0), tracks), loss=None, level=1.0)
        short.observe_motion(sample, ms / 1000, writer.control_epoch, metered=False)

    if follow:
        observe(900, 0.2)
        tick(900)
        observe(940, 0.24)
        tick(940)
        tick(995)
    tick(1095)
    counter = (MoveCounter(
        beats=[CounterBeat(control='k', companion=companion, hold_ms=60),
               CounterBeat(control='r', at_ms=100, hold_ms=70)],
        earliest_ms=180, latest_ms=67 - slack, authorized=True,
    ) if multi else None)
    now_ms[0] = 1097
    prefix = Prefix(source='synth', width=4, height=4, lead_ms=164, threshold=0.8, features='01' * 64)
    short.offer_contact(Forecast(3, 1000, 1000, 1164, 0.8, 1.0, False),
                        Move(number=3, name='offline', prefixes=[prefix], counter=counter),
                        3, 1.0, writer.control_epoch, age_ms=97)
    app = short.appointment
    assert app is not None
    if follow:
        observe(1000)
    if mode == 'overlap':
        player.add('k')
    tick(1098, 1095)
    trial = short.history[-1]

    def snap():
        row = next(r for r in writer.trials_at(1200, through_ms=now_ms[0]) if r['reason'] == 'timed_guard')
        op = short.guard_journal.opportunity_snapshot_at(through_ms=now_ms[0])[-1]
        return NS(ms=now_ms[0], down=sorted(writer.down), active=writer.chunks.active_label,
                  reflex_active=writer.chunks.reflex is not None,
                  state=trial['state'], evidence=row['state'], life=op['lifecycle'], pressed=op.get('pressed'))

    first = snap()
    later = app.end * 1000 if exact else 1102
    if exact:
        assert later / 1000 == app.end
    if follow:
        observe(1101 if exact else 1102)
    tick(later, 1101 if exact else None)
    player.clear()
    tick(1172)
    tick(1205)
    tick(1300)
    final = snap()
    history = [dict(ev) for ev in short.history]
    writer.release()
    return NS(first=first, final=final, edges=edges, transfers=transfers, history=history)


@pytest.mark.parametrize(('mode', 'slack', 'exact', 'expect_follow_press'), [
    ('retrigger', 2, False, True),      # Expired guard clears before after_clear busy check
    ('refused', 2, False, True),        # Late preflight refusal clears before after_clear
    ('device_busy', 2, False, True),    # Single-beat late ControlBusy clears before after_clear
    ('overlap', 2, False, True),        # Single-beat player overlap expired by 1102 clears before after_clear
    ('transfer', 2, False, True),       # Late refusal + companion transfer clears before after_clear
    ('retrigger', 16, False, False),    # Still-valid window continues to block after_clear
    ('retrigger', 5, True, False),      # Exact deadline equality continues to block after_clear
    ('slow_down', 2, False, False),     # In-window started guard continues to block after_clear
])
def test_expired_guard_occupancy_allows_fresh_after_clear_while_valid_guard_blocks(
    mode: str, slack: int, exact: bool, expect_follow_press: bool,
):
    res = _run_boundary(mode, follow=True, slack=slack, exact=exact,
                        companion=None if mode == 'retrigger' else 'd')
    j_downs = [t for t, k, down, who in res.edges if k == 'j' and down and who == 'after_clear']
    follow = next(ev for ev in res.history if ev['reason'] == 'after_clear')
    if expect_follow_press:
        assert j_downs == [1102] and follow['state'] == 'finished'
    else:
        assert j_downs == [] and follow['state'] == 'busy' and follow['blocked_by'] == 'timed_guard'


@pytest.mark.parametrize('mode', ['slow_up', 'refused', 'device_busy', 'transfer'])
def test_single_beat_overdue_on_same_tick_retires_immediately_and_handles_companion(mode: str):
    res = _run_boundary(mode, multi=False, at=1101, companion=None if mode == 'slow_up' else 'd')
    assert res.first.ms == 1101
    assert not res.first.reflex_active
    assert res.first.active == ('chunk:oneshot' if mode == 'slow_up' else None)
    assert res.first.state == 'expired' and res.first.evidence == 'expired'
    assert res.first.life == 'dispatched_unpressed' and not res.first.pressed
    assert res.first.down == []
    if mode == 'transfer':
        assert res.transfers == [(1101, 'd')]
        assert not any(k == 'd' and not down for _, k, down, _ in res.edges)
    elif mode in ('refused', 'device_busy'):
        assert any(k == 'd' and not down for _, k, down, _ in res.edges)
    trial = next(ev for ev in res.history if ev['reason'] == 'timed_guard')
    if mode in ('refused', 'device_busy', 'transfer'):
        assert trial['yielded']['k'] == 'occupied'


@pytest.mark.parametrize(('mode', 'at', 'expect_beat1'), [
    ('refused', 1099, True),      # In-window preflight refusal at exact end -> valid beat-0 yield
    ('refused', 1101, False),     # Overdue preflight refusal -> expires whole multi-beat counter
    ('transfer', 1099, True),     # In-window refusal + companion transfer -> beat 1 survives
    ('transfer', 1101, False),    # Overdue refusal + companion transfer -> expires whole counter, transfers d
    ('overlap', 1101, True),      # In-window player overlap at 1098 -> beat 1 survives
    ('slow_down', 1101, True),    # In-window primary press returning late -> remains executed + beat 1
    ('device_busy', 1101, True),  # In-window reflex_edge call raising ControlBusy late -> beat 1 survives, no late beat 0
])
def test_multibeat_distinguishes_in_window_yield_from_late_preflight_refusal(
    mode: str, at: int, expect_beat1: bool,
):
    res = _run_boundary(mode, multi=True, at=at)
    r_downs = [t for t, k, down, who in res.edges if k == 'r' and down and who == 'timed_guard']
    if expect_beat1:
        assert r_downs == [1205]
    else:
        assert r_downs == []
        assert res.first.state == 'expired' and res.first.life == 'dispatched_unpressed'
    if mode == 'transfer':
        assert len(res.transfers) == 1 and res.transfers[0][1] == 'd'
        assert not any(k == 'd' and not down for _, k, down, _ in res.edges)
    if mode == 'slow_down':
        trial = next(ev for ev in res.history if ev['reason'] == 'timed_guard')
        assert trial['primary_beats'] == [0, 1] and res.final.life == 'executed'


@pytest.mark.parametrize(('kind', 'scenario', 'expect_lead'), [
    ('move', 'expired', 110),
    ('move', 'yield', 110),
    ('move', 'fallback_expired', 110),
    ('move', 'success', 90),
    ('move', 'fallback_success', 90),
    ('impact', 'expired', 110),
    ('impact', 'yield', 110),
    ('impact', 'fallback_expired', 110),
    ('impact', 'success', 90),
    ('impact', 'fallback_success', 90),
    ('move', 'later_same', 110),
    ('move', 'later_different', 110),
])
def test_next_offer_pending_uses_only_beat0_primary_press(kind: str, scenario: str, expect_lead: int):
    now = [1.0]
    edges: list[tuple[int, str, bool]] = []
    player: set[str] = set()

    def verify(key, *_):
        if key == 'k' and scenario in ('expired', 'fallback_expired'):
            now[0] = 1.181
        return True

    device = NS(verify_reflex=verify, check=lambda: None,
                reflex_edge=lambda k, down: edges.append((round(now[0] * 1000), k, down)))
    inputs = NS(dispatched=lambda *_: None, player=NS(shared_state=lambda: (0, frozenset(player))))
    scope = NS(max_ms=None, area=AREA, controls=['k', 'd', 'j', 'r'])
    short = ShortHorizon(frozenset(), scope.controls, lambda *_, **kw: None)
    writer = DriveScheduler(device, inputs, 0.0, scope, clock=lambda: now[0], short=short)

    def tick(ms: int):
        now[0] = ms / 1000
        match = DriveMatch(score=1.0, x=0, y=0, scale=1.0, anchor_score=1.0, generation=3, offset=None)
        writer.tick(Signal(revision=1, seq=ms, captured=now[0], arrived=now[0],
                           since=1.0, streak=2, match=match, controls=()), 1, Tuning(), lambda: False)

    plan_kw = dict(control='k', companion='d', hold_ms=100, earliest_ms=150, latest_ms=70)
    guard = GuardPlan(**plan_kw)
    prefix = Prefix(source='synth', width=4, height=4, lead_ms=250, threshold=0.8, features='01' * 64)
    counter = (MoveCounter(
        beats=[CounterBeat(control='k', companion='d', hold_ms=100),
               CounterBeat(control='k' if scenario == 'later_same' else 'r', at_ms=120, hold_ms=60)],
        earliest_ms=150, latest_ms=70, authorized=True,
    ) if scenario.startswith('later') else None)
    if kind == 'move':
        move = Move(number=3, name='offline', prefixes=[prefix], counter=counter)
    else:
        ev = ImpactEvidence(key='f' * 32, response=ResponseWindow(**plan_kw), before=0.95, after=0.9, reaction_ms=60)
        move = TimingProposal(evidence=ev, finding='no_press', anchor_frame=500, observed_horizon_ms=250,
                              target_lead_ms=110, after_anchor_ms=140, next_test='first_trial')
    if scenario.startswith('fallback'):
        guard = GuardPlan(control='j', hold_ms=100, earliest_ms=150, latest_ms=70,
                          fallback=GuardFallback(control='k', companion='d', hold_ms=100))
    short.publish(3, None, guard=guard)
    writer.pending = (3, Drive(view='pan', keys=[]))

    def offer(ms: int):
        now[0] = ms / 1000
        fc = (Forecast(3, ms, ms, ms + 250, 0.91, 1.0, True) if kind == 'move' else
              Forecast(None, ms, ms, ms + 250, 0.91, 1.0, False, subject=2, impact_key=move.evidence.key))
        short.offer_contact(fc, move, 3, now[0], writer.control_epoch, age_ms=0)
        assert short.appointment is not None
        return short.appointment

    tick(1000)
    assert offer(1000).lead == 110
    if scenario.startswith('fallback'):
        short.state_reading = (writer.control_epoch, 1.14, frozenset({'j'}))
    if scenario.startswith('later') or scenario == 'yield':
        player.add('k')
    tick(1141)
    tick(1190)
    player.clear()
    for ms in (1250, 1270, 1350):
        tick(ms)
    trial = short.history[-1]
    op = short.guard_journal.opportunity_snapshot()[-1]
    if scenario.startswith('fallback'):
        short.state_reading = None
        short.apply_tactical_guard(GuardPlan(**plan_kw), frame=1350)
    nxt = offer(1500)
    assert nxt.lead == expect_lead
    assert round(nxt.due * 1000) == 1750 - expect_lead
    if scenario.startswith('later'):
        assert trial['primary_beats'] == [1]
        assert trial_primary_pressed(trial) is True and op['lifecycle'] == 'executed'
        assert trial_first_primary_pressed(trial) is False
    writer.release()


def test_trial_first_primary_pressed_rejects_bool_companion_and_beat1_only():
    assert not trial_first_primary_pressed({'control': 'k', 'presses': {'d': 1}, 'primary_presses': {}})
    assert not trial_first_primary_pressed({'control': 'k', 'presses': {'k': 1}, 'primary_presses': {'k': 1}, 'primary_beats': [1]})
    assert not trial_first_primary_pressed({'control': 'k', 'presses': {'k': 1}, 'primary_presses': {'k': 1}, 'primary_beats': [False]})
    assert trial_first_primary_pressed({'control': 'k', 'presses': {'d': 1, 'k': 1}, 'primary_presses': {'k': 1}, 'primary_beats': [0]})
    assert trial_first_primary_pressed({'control': 'k', 'presses': {'k': 1}})
