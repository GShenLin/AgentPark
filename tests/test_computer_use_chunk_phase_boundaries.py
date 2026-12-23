"""Offline regressions for exact monotonic [start, end) chunk phase boundaries."""
from __future__ import annotations

from math import inf, nextafter
from types import SimpleNamespace as NS

import pytest

from src.computer_use.realtime.action_space import ActionChunk, ChunkAction
from src.computer_use.realtime.chunk_runner import ChunkRunner
from src.computer_use.realtime.color_cues import ColorCue
from src.computer_use.realtime.drive import Drive, DriveMatch, DriveScheduler
from src.computer_use.realtime.move_clock import Forecast, GuardPlan, Move, MoveCounter, Prefix
from src.computer_use.realtime.move_playbook import CounterBeat, CounterProposal
from src.computer_use.realtime.policy import Box, Signal, Tuning
from src.computer_use.realtime.short_horizon import ShortHorizon


ORIGINS = [0.0, 1.0, 2.10, 2.12, 1000.0, 654321.125]
AREA = Box(x=0, y=0, width=24, height=24)


def _edge_triplets(exact: float) -> list[tuple[str, float]]:
    return [
        ('before', nextafter(exact, -inf)),
        ('at', exact),
        ('after', nextafter(exact, inf)),
    ]


@pytest.mark.parametrize('origin', ORIGINS)
@pytest.mark.parametrize('mode', ['finite', 'train'])
def test_chunk_half_open_monotonic_endpoints_separate_adjacent_floats(origin: float, mode: str):
    if mode == 'finite':
        steps = [
            ChunkAction(control='k', duration_ms=160),
            ChunkAction(control='r', at_ms=300, duration_ms=180),
        ]
        offsets = [0, 160, 300, 480]
    else:
        steps = [ChunkAction(control='k', duration_ms=160, count=2, every_ms=300)]
        offsets = [0, 160, 300, 460]
    chunk = ActionChunk(steps=steps)
    for offset in offsets:
        exact = origin + offset / 1000
        for side, now in _edge_triplets(exact):
            runner = ChunkRunner()
            assert runner.trigger_reflex(chunk, 'phase_test', origin, cooldown_ms=0)
            end = runner.reflex.action_end
            expected = {
                step.control
                for step in steps
                for a, b in step.windows()
                if origin + a / 1000 <= now < origin + b / 1000
            }
            actual, _ = runner.active_controls(now)
            assert actual == expected, (origin, mode, offset, side, now, actual, expected)
            assert (runner.reflex is not None) == (now < end)
            if now >= end:
                assert runner.chunks_completed == 1


@pytest.mark.parametrize('origin', [1.0, 2.12, 654321.125])
def test_large_pulse_train_boundaries_are_exact_in_o1(origin: float):
    step = ChunkAction(control='k', at_ms=40, duration_ms=60, count=64, every_ms=130)
    for pulse in (0, 1, 31, 63):
        start_ms = 40 + pulse * 130
        end_ms = start_ms + 60
        for bound_ms, is_start in ((start_ms, True), (end_ms, False)):
            exact = origin + bound_ms / 1000
            for side, now in _edge_triplets(exact):
                want = (side != 'before') if is_start else (side == 'before')
                assert step.pressed_at(origin, now) is want, (origin, pulse, bound_ms, side)


@pytest.mark.parametrize('origin', [1.0, 2.12, 654321.125])
def test_repeating_chunk_boundaries_cycles_repeat_from_and_skip_opening(origin: float):
    # Opening hold [0, 500) crosses repeat_from_ms=200; pulse train [0, 50) & [200, 250) repeats from 200.
    chunk = ActionChunk(
        steps=[
            ChunkAction(control='w', at_ms=0, duration_ms=500),
            ChunkAction(control='k', at_ms=0, duration_ms=50, count=2, every_ms=200),
        ],
        repeat=True,
        repeat_from_ms=200,
        interval_ms=600,
    )
    cycle = chunk.cycle_ms - chunk.repeat_from_ms  # 600 - 200 = 400
    assert cycle == 400

    # Normal start: opening hold finishes once at +500ms, cycle 1 starts at +600ms without replaying opening.
    for offset_ms, expect_before, expect_at, cycles_before, cycles_at in [
        (50, {'w', 'k'}, {'w'}, 0, 0),
        (200, {'w'}, {'w', 'k'}, 0, 0),
        (250, {'w', 'k'}, {'w'}, 0, 0),
        (500, {'w'}, set(), 0, 0),
        (600, set(), {'k'}, 0, 1),
        (650, {'k'}, set(), 1, 1),
        (1000, set(), {'k'}, 1, 2),
    ]:
        exact = origin + offset_ms / 1000
        for side, now, expected, exp_cycles in [
            ('before', nextafter(exact, -inf), expect_before, cycles_before),
            ('at', exact, expect_at, cycles_at),
        ]:
            runner = ChunkRunner()
            runner.set_policy(chunk, [], origin)
            actual, _ = runner.active_controls(now)
            assert actual == expected, (origin, offset_ms, side, actual, expected)
            assert runner.chunks_completed == exp_cycles

    # skip_opening=True starts directly at repeat_from_ms=200 with exact cycle boundaries.
    for offset_ms, expect_before, expect_at, cycles_before, cycles_at in [
        (50, {'k'}, set(), 0, 0),
        (400, set(), {'k'}, 0, 1),
        (450, {'k'}, set(), 1, 1),
        (800, set(), {'k'}, 1, 2),
    ]:
        exact = origin + offset_ms / 1000
        for side, now, expected, exp_cycles in [
            ('before', nextafter(exact, -inf), expect_before, cycles_before),
            ('at', exact, expect_at, cycles_at),
        ]:
            runner = ChunkRunner()
            runner.set_policy(chunk, [], origin)
            runner.base.skip_opening = True
            actual, _ = runner.active_controls(now)
            assert actual == expected, ('skip_opening', origin, offset_ms, side, actual, expected)
            assert runner.chunks_completed == exp_cycles


@pytest.mark.parametrize('origin', [1.0, 2.12, 654321.125])
def test_same_key_step_roles_switch_cleanly_at_exact_boundary(origin: float):
    # Back-to-back steps on the same control switch beat roles cleanly with zero overlap or gap.
    chunk = ActionChunk(steps=[
        ChunkAction(control='k', at_ms=0, duration_ms=160),
        ChunkAction(control='k', at_ms=160, duration_ms=140),
    ])
    roles = ((0, 'primary'), (1, 'primary'))
    boundary = origin + 160 / 1000
    for side, now, exp_role in [
        ('before', nextafter(boundary, -inf), (0, 'primary')),
        ('at', boundary, (1, 'primary')),
    ]:
        runner = ChunkRunner()
        assert runner.trigger_reflex(chunk, 'same_key', origin, cooldown_ms=0, step_roles=roles)
        controls, _ = runner.active_controls(now)
        assert controls == {'k'} and runner.reflex.active_step_roles == {'k': exp_role}, (origin, side)

    end = origin + 300 / 1000
    runner = ChunkRunner()
    assert runner.trigger_reflex(chunk, 'same_key', origin, cooldown_ms=0, step_roles=roles)
    controls, _ = runner.active_controls(end)
    assert controls == set() and runner.reflex is None


def test_cue_recovery_and_repeated_tail_match_exact_action_end():
    origin = 1.0
    cue = ColorCue(hue=45, region=AREA, rise=0.2, control='k', recovery_ms=140)
    chunk = ActionChunk(steps=[ChunkAction(control='k', duration_ms=160, count=2, every_ms=300)])
    runner = ChunkRunner()
    ev = dict(frame=1, presses={'k': 1})
    assert runner.trigger_reflex(chunk, 'cue_test', origin, cooldown_ms=0, cue=cue, event=ev)
    state = runner.reflex
    # First pulse ends at exact 1.0 + 160/1000 == 1.16: repeated_tail must be False before and True at 1.16.
    first_end = origin + 160 / 1000
    assert not state.repeated_tail(nextafter(first_end, -inf), 'x')
    assert state.repeated_tail(first_end, 'x')

    # Action ends at exact 1.0 + 460/1000 == 1.46 -> enters recovery (still live, no controls, preempts base).
    act_end = state.action_end
    assert runner.active_controls(nextafter(act_end, -inf)) == ({'k'}, False)
    assert runner.active_controls(act_end) == (set(), True)
    assert runner.reflex is state

    # Recovery ends at exact state.recovery_end -> finishes cleanly.
    rec_end = state.recovery_end
    assert runner.active_controls(nextafter(rec_end, -inf)) == (set(), True)
    assert runner.reflex is state
    assert runner.active_controls(rec_end) == (set(), False)
    assert runner.reflex is None and runner.chunks_completed == 1


@pytest.mark.parametrize(('selected_ms', 'ticks', 'expect_second_ms'), [
    (2100, [2420], 2420),          # Original schedule (started_at=2.10, receipt=2.12 -> timeline NOT reset)
    (2120, [2420], 2420),          # Exact beat-1 start 2.12 + 300/1000 == 2.42 fires immediately
    (2120, [2420, 2428], 2420),    # Does not slip to next tick 2428
    (2120, [2419, 2421], 2421),    # 2419 (< 2.42) never fires early; 2421 fires on time
])
def test_drive_scheduler_two_beat_exact_start_and_no_early_press(
    selected_ms: int, ticks: list[int], expect_second_ms: int,
):
    ledger: list[tuple[int, str, bool]] = []
    short = ShortHorizon(
        frozenset(),
        {'mouse_right', 'shift', 'd', 'a'},
        lambda ms, _gen, key, down, *_rest: ledger.append((ms, key, down)),
    )
    short.publish(1, None, guard=GuardPlan(control='a', hold_ms=100, earliest_ms=200, latest_ms=60, interrupt=True))
    prefix = Prefix(source='synth', width=4, height=4, lead_ms=240, threshold=0.8, features='01' * 64)
    move = Move(number=1, name='offline', prefixes=[prefix])
    plan = CounterProposal(
        move_id=1,
        beats=[
            CounterBeat(control='mouse_right', at_ms=0, hold_ms=160),
            CounterBeat(control='shift', companion='d', at_ms=300, hold_ms=180),
        ],
        earliest_ms=220,
        latest_ms=60,
        interrupt=True,
        reason='exact phase boundary test',
    )
    move.counter = plan.to_move_counter(short.controls, authorized=True)
    forecast = Forecast(1, 10, 2000, 2240, 0.9, 1.0, False)

    now = [2.0]
    calls: list[tuple[int, str, bool]] = []

    def verify(key, *_):
        if key == 'mouse_right':
            now[0] = 2.120
        return True

    device = NS(
        check=lambda: None,
        verify_reflex=verify,
        reflex_edge=lambda k, down: calls.append((round(now[0] * 1000), k, down)),
    )
    scope = NS(max_ms=None, area=AREA, controls=sorted(short.controls))
    writer = DriveScheduler(device, NS(dispatched=lambda *_args: None), 0.0, scope, clock=lambda: now[0])
    writer.short = short
    writer.pending = (1, Drive(view='pan', keys=[]))
    match = DriveMatch(score=1.0, x=0, y=0, scale=1.0, anchor_score=1.0, generation=1, offset=None)

    def tick(ms: int, seq: int):
        now[0] = ms / 1000
        sig = Signal(revision=1, seq=seq, captured=now[0], arrived=now[0],
                     since=2.0, streak=2, match=match, controls=())
        writer.tick(sig, 1, Tuning(), lambda: False)

    tick(2095, 19)
    short.offer_contact(forecast, move, 1, 2.0, writer.control_epoch)
    tick(selected_ms, 20)
    state = writer.chunks.reflex
    assert state is not None and state.first_press_completed and state.started_at == selected_ms / 1000
    for seq, ms in enumerate([2300, *ticks, 2620], 21):
        tick(ms, seq)
    writer.release()

    expected = [
        (2120, 'mouse_right', True),
        (2300, 'mouse_right', False),
        (expect_second_ms, 'd', True),
        (expect_second_ms, 'shift', True),
        (2620, 'd', False),
        (2620, 'shift', False),
    ]
    assert sorted(calls) == sorted(expected)
    assert calls == ledger and not writer.down
    assert state.event['primary_presses'] == {'mouse_right': 1, 'shift': 1}
