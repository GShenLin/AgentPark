"""Deterministic boundary-crossing and carried-step ownership tests for NavigationScheduler."""
from __future__ import annotations

import pytest

from src.computer_use.fast_actor.contracts import FastActorDecision
from src.computer_use.fast_actor.reflex import ActorPlan
from src.computer_use.realtime.navigation import MotionDecision, NavigationScheduler, Proposal
from src.computer_use.realtime.policy import Match, Signal, Tracker, Tuning
from src.computer_use.step_schema import check_actor_steps
from tests.test_computer_use_navigation import BOX, HOLD, Harness, TUNING

SIZE = (128, 96)
BASE = 1.0


def _step_clock(*readings: float):
    seq = iter(readings)
    last = readings[-1]
    return lambda: next(seq, last)


def _signal(at: float = .349) -> Signal:
    return Signal(2, at, at, 0, Match(1., 11, 11, 1, 1), dict(player_available=True), 0., 2, 1)


def _journal(h: Harness) -> list[tuple[int, str | None, bool]]:
    return [(edge.step, edge.key, edge.down) for edge, *_ in h.journal]


def _setup_carry_plan(*, suffix_steps: list[dict] | None = None, hold_a_at_300: bool = False):
    head = [
        dict(action='hold_key', key='w', duration_ms=350),
        dict(action='hold_key', key='a', at_ms=300, duration_ms=50),
    ]
    decision = FastActorDecision(
        kind='act_sequence',
        summary='two keys',
        steps=head,
        continuation=dict(anchor=BOX, controls=['w', 'a'], review_at_ms=30, max_ms=700),
    )
    assert check_actor_steps(decision.steps, SIZE)
    plan = ActorPlan(decision, SIZE, None, '', 1)
    next_steps = suffix_steps or [dict(action='hold_key', key='a', duration_ms=350)]
    suffix = MotionDecision(kind='append', summary='carry', steps=next_steps)
    assert check_actor_steps(suffix.steps, SIZE)
    tail = plan.navigation.segment(suffix.steps, offset=350, first_step=len(head))

    h = Harness()
    s = NavigationScheduler(plan.edges, h, h.inputs, 0., clock=h.clock)
    h.advance(s, 0)
    h.now = .2
    s.offer(Proposal('append', tuple(tail), 8, 'carry', 30))
    h.advance(s, 200)
    assert h.events == [('w', True)]
    if hold_a_at_300:
        h.advance(s, 300)
        assert h.events == [('w', True), ('a', True)]
    return h, s


@pytest.mark.parametrize('mode,readings,expected_stop', [
    ('blocked', (.349999, .349999), 'control_conflict'),
    ('blocked', (.349999, .350001), 'control_conflict'),
    ('blocked', (.350001, .350001), 'control_conflict'),
    ('stale', (.349999, .381), 'stale_edge'),
    ('stale', (.381, .381), 'stale_edge'),
])
def test_unpressed_carried_key_rejected_or_stale_is_never_counted_completed(mode, readings, expected_stop):
    h, s = _setup_carry_plan()
    if mode == 'blocked':
        h.reject = 'a'
    s.clock = _step_clock(*readings)
    s.tick(_signal(.349), 0, TUNING, lambda: False)
    assert s.stop_reason == expected_stop
    assert not s.held and s.down == {}
    assert h.events == [('w', True), ('w', False)]
    assert _journal(h) == [(0, 'w', True), (0, 'w', False)]
    assert s.completed == set() and s.stats()['completed_steps'] == 0
    if mode == 'blocked':
        assert s.conflicts == 1


@pytest.mark.parametrize('hold_a_at_300,readings', [
    (False, (.349999, .350001)),
    (False, (.350001, .350001)),
    (False, (.349999, .349999, .349999, .349999, .350001)),
    (True, (.349999, .350001)),
    (True, (.350001, .350001)),
])
def test_carried_key_handoff_preserves_press_step_and_assigns_release_to_continuation(hold_a_at_300, readings):
    h, s = _setup_carry_plan(hold_a_at_300=hold_a_at_300)
    s.clock = _step_clock(*readings)
    s.tick(_signal(.349), 0, TUNING, lambda: False)
    assert s.stop_reason is None
    assert h.events == [('w', True), ('a', True), ('w', False)]
    assert _journal(h) == [(0, 'w', True), (1, 'a', True), (0, 'w', False)]
    assert s.completed == {0, 1} and s.down == {'a': 2}
    assert s.next_deadline == pytest.approx(.7)

    s.clock = h.clock
    h.cancelled = True
    h.advance(s, 351)
    assert s.stop_reason == 'cancelled' and not s.held and s.down == {}
    assert h.events == [('w', True), ('a', True), ('w', False), ('a', False)]
    assert _journal(h)[-1] == (2, 'a', False)
    assert s.completed == {0, 1} and s.stats()['completed_steps'] == 2


@pytest.mark.parametrize('hold_a_at_300,readings', [
    (False, (.349999, .350001)),
    (False, (.349999, .349999, .349999, .349999, .350001)),
    (True, (.349999, .350001)),
])
def test_carried_key_completes_all_steps_after_boundary_crossing(hold_a_at_300, readings):
    h, s = _setup_carry_plan(hold_a_at_300=hold_a_at_300)
    s.clock = _step_clock(*readings)
    s.tick(_signal(.349), 0, TUNING, lambda: False)
    assert s.completed == {0, 1} and s.down == {'a': 2}

    s.clock = h.clock
    h.advance(s, 700)
    assert s.finished and not s.held
    assert h.events == [('w', True), ('a', True), ('w', False), ('a', False)]
    assert _journal(h) == [(0, 'w', True), (1, 'a', True), (0, 'w', False), (2, 'a', False)]
    assert s.completed == {0, 1, 2}
    assert s.stats()['completed_steps'] == s.stats()['total_steps'] == 3


@pytest.mark.parametrize('hold_a_at_300', [False, True])
def test_before_boundary_does_not_handoff_or_complete_early(hold_a_at_300):
    h, s = _setup_carry_plan(hold_a_at_300=hold_a_at_300)
    s.clock = _step_clock(.349999, .349999)
    s.tick(_signal(.349), 0, TUNING, lambda: False)
    assert s.stop_reason is None
    assert h.events == [('w', True), ('a', True)]
    assert s.completed == set() and s.down == {'w': 0, 'a': 1}
    assert s.next_deadline == pytest.approx(.35)


def test_partial_carry_counts_only_held_key_when_second_carried_key_conflicts():
    suffix_steps = [
        dict(action='hold_key', key='w', duration_ms=350),
        dict(action='hold_key', key='a', duration_ms=350),
    ]
    h, s = _setup_carry_plan(suffix_steps=suffix_steps)
    h.reject = 'a'
    s.clock = _step_clock(.349999, .350001)
    s.tick(_signal(.349), 0, TUNING, lambda: False)
    assert s.stop_reason == 'control_conflict' and not s.held
    assert h.events == [('w', True), ('w', False)]
    assert _journal(h) == [(0, 'w', True), (2, 'w', False)]
    assert s.completed == {0} and s.stats()['completed_steps'] == 1


def test_unanswered_review_crossing_boundary_transitions_to_late():
    h = Harness()
    s = h.navigation([dict(HOLD, duration_ms=350)])
    h.advance(s, 0)
    s.clock = _step_clock(.349999, .350001)
    s.tick(_signal(.349), 0, TUNING, lambda: False)
    assert s.finished and not s.held
    assert h.events == [('w', True), ('w', False)]
    assert s.outcome == 'late' and s.stats()['continuation'] == 'late'
    assert s.stats()['completed_steps'] == s.stats()['total_steps'] == 1


def _setup_tracked_guard_case(*, at_ms: int, captured_ms: float, carry_w: bool):
    tuning = Tuning()
    head = [
        dict(action='hold_key', key='w', at_ms=0, duration_ms=350),
        dict(action='hold_key', key='a', at_ms=at_ms, duration_ms=350 - at_ms),
    ]
    decision = FastActorDecision(
        kind='act_sequence',
        summary='approach',
        steps=head,
        continuation=dict(anchor=BOX, controls=['w', 'a'], review_at_ms=30, max_ms=700),
    )
    tail_keys = ('w', 'a') if carry_w else ('a',)
    tail = MotionDecision(
        kind='append',
        summary='continue',
        steps=[dict(action='hold_key', key=k, at_ms=0, duration_ms=350) for k in tail_keys],
    )
    assert check_actor_steps(decision.steps, SIZE) and check_actor_steps(tail.steps, SIZE)
    plan = ActorPlan(decision, SIZE, None, '', 1)
    next_edges = tuple(plan.navigation.segment(tail.steps, offset=350, first_step=2))

    h = Harness()
    s = NavigationScheduler(plan.edges, h, h.inputs, BASE, clock=h.clock)
    tracker = Tracker(plan.navigation.anchor)
    seq = 0

    def observe(ms: float) -> Signal:
        nonlocal seq
        seq += 1
        stamp = BASE + ms / 1000
        return tracker.observe(seq, stamp, 0, Match(1., 11, 11, 1, 1), dict(player_available=True),
                               tuning, captured=stamp)

    observe(-10)
    for ms in (0, 50, 100, 150, 200, 250):
        h.now = BASE + ms / 1000
        sig = observe(ms)
        if ms == 200:
            s.offer(Proposal('append', next_edges, sig.seq, 'continue', 30))
        s.tick(sig, 0, tuning, lambda: False)
    if captured_ms > 325:
        observe(310)
    signal = observe(captured_ms)
    assert s.down == {'w': 0} and s.outcome == 'append' and s.completed == set()
    assert s.queue[0].key == 'a' and s.queue[0].down and s.queue[0].at_ms == at_ms
    return h, s, signal, tuning


@pytest.mark.parametrize('reason', ['frame', 'due'])
@pytest.mark.parametrize('carry_w', [True, False])
@pytest.mark.parametrize('crossing', ['before', 'edge', 'guard'])
def test_stale_guard_crossing_hands_off_only_held_carried_key_with_exact_trace(reason, carry_w, crossing):
    early = crossing == 'before'
    first = 348.999 if early else 349.999
    last = 349.001 if early else 350.001
    at_ms = 300 if reason == 'frame' else (269 if early else 270)
    captured_ms = (269 if early else 270) if reason == 'frame' else first - .999
    h, s, signal, tuning = _setup_tracked_guard_case(at_ms=at_ms, captured_ms=captured_ms, carry_w=carry_w)

    edge = last if crossing == 'edge' else first
    frame = last if reason == 'frame' or crossing == 'edge' else first
    stamps = [first, edge, frame] + ([last] if reason == 'due' else []) + [351., 351.]
    trace = []
    calls = iter(stamps)

    def clock():
        ms = next(calls)
        trace.append(('clock', ms))
        return BASE + ms / 1000

    def cancelled():
        trace.append(('cancelled', False))
        return False

    orig_verify = h.verify_reflex

    def verify_reflex(key, area, player_hold):
        trace.append(('verify', key))
        return orig_verify(key, area, player_hold)

    h.verify_reflex = verify_reflex
    s.clock = clock
    s.tick(signal, 0, tuning, cancelled)

    expected_trace = [
        ('clock', first), ('cancelled', False), ('clock', edge),
        ('verify', 'a'), ('cancelled', False), ('clock', frame),
    ]
    if reason == 'due':
        expected_trace.append(('clock', last))
    expected_trace.extend([('clock', 351.), ('clock', 351.)])
    assert trace == expected_trace
    assert s.stop_reason == 'stale_edge' and not s.down
    assert h.events == [('w', True), ('w', False)]
    assert s.stats()['continuation'] == 'append'

    handed_off = carry_w and not early
    assert s.completed == ({0} if handed_off else set())
    assert s.stats()['completed_steps'] == int(handed_off)
    assert _journal(h) == [(0, 'w', True), (2 if handed_off else 0, 'w', False)]


def test_pre_dispatch_cancel_short_circuits_before_guard_clock_reads():
    h, s, signal, tuning = _setup_tracked_guard_case(at_ms=300, captured_ms=270, carry_w=True)
    trace = []
    calls = iter((349.999, 349.999, 351., 351.))
    cancel_seq = iter((False, True))

    def clock():
        ms = next(calls)
        trace.append(('clock', ms))
        return BASE + ms / 1000

    def cancelled():
        value = next(cancel_seq)
        trace.append(('cancelled', value))
        return value

    orig_verify = h.verify_reflex

    def verify_reflex(key, area, player_hold):
        trace.append(('verify', key))
        return orig_verify(key, area, player_hold)

    h.verify_reflex = verify_reflex
    s.clock = clock
    s.tick(signal, 0, tuning, cancelled)

    assert trace == [
        ('clock', 349.999), ('cancelled', False), ('clock', 349.999),
        ('verify', 'a'), ('cancelled', True), ('clock', 351.), ('clock', 351.),
    ]
    assert s.stop_reason == 'stale_edge' and not s.down
    assert h.events == [('w', True), ('w', False)]
    assert s.completed == set() and s.stats()['completed_steps'] == 0
    assert _journal(h) == [(0, 'w', True), (0, 'w', False)]
