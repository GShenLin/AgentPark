"""Independent offline regressions for first-press physical deadline enforcement."""
from __future__ import annotations

from types import SimpleNamespace as NS

import pytest

from src.computer_use.realtime.action_space import ActionChunk, ChunkAction
from src.computer_use.realtime.color_cues import CueEdge
from src.computer_use.realtime.drive import Drive, DriveMatch, DriveScheduler
from src.computer_use.realtime.move_clock import Forecast, GuardFallback, GuardPlan, Move
from src.computer_use.realtime.move_playbook import CounterBeat, MoveCounter
from src.computer_use.realtime.policy import Box, Signal, Tuning
from src.computer_use.realtime.short_horizon import ShortHorizon


AREA = Box(x=0, y=0, width=24, height=24)
CONTROLS = ['w', 'a', 'd', 'k', 'r', 'mouse_right']


def _make_harness(*, guard: GuardPlan, drive: Drive | None = None,
                  verify_hook=None, partner_player=None):
    now = [1.0]
    edges: list[tuple[float, str, bool, str | None]] = []

    def verify(key, *args):
        if verify_hook is not None:
            return verify_hook(key, now)
        return True

    def send(key, down):
        active = writer.chunks.reflex
        edges.append((now[0], key, down, active.reason if active else None))

    device = NS(
        verify_reflex=verify,
        check=lambda: None,
        reflex_edge=send,
        relinquish_reflex=lambda key: None,
    )
    inputs = NS(
        dispatched=lambda *args: None,
        relinquish=lambda *args: None,
        player=partner_player,
    )
    scope = NS(max_ms=None, area=AREA, controls=CONTROLS)
    writer = DriveScheduler(device, inputs, 0.0, scope, clock=lambda: now[0])
    short = writer.short = ShortHorizon(frozenset(), scope.controls, lambda *args: None)
    short.publish(3, None, guard=guard)
    writer.pending = (3, drive if drive is not None else Drive(view='pan', keys=[]))

    def tick(t: float, seq: int, capture: float, *, generation: int = 3,
             cue_edges: tuple[CueEdge, ...] = ()):
        now[0] = t
        match = DriveMatch(
            score=1.0, x=0, y=0, scale=1.0, anchor_score=1.0,
            generation=generation, offset=None, cue_edges=cue_edges,
        )
        sig = Signal(
            revision=1, seq=seq, captured=capture, arrived=capture,
            since=1.0, streak=2, match=match, controls=(),
        )
        writer.tick(sig, 1, Tuning(), lambda: False)

    def offer(*, captured: float = 1.0, contact_ms: int = 1164, age_ms: int = 97,
              move_num: int = 3, counter: MoveCounter | None = None):
        move = Move.model_construct(number=move_num, name=f'm{move_num}', prefixes=[], counter=counter)
        short.offer_contact(
            Forecast(move_num, 99, 1000, contact_ms, 0.8, 1.0, False),
            move, 3, captured, writer.control_epoch, age_ms=age_ms,
        )
        return short.appointment

    return NS(writer=writer, short=short, edges=edges, now=now, tick=tick, offer=offer)


@pytest.mark.parametrize(('verify_at', 'expect_press'), [
    (1.0994, True),    # Exact monotonic equality still valid
    (1.09945, False),  # Rounds to 1099ms, but strictly past 1.0994 -> must block
])
def test_sub_millisecond_monotonic_deadline_never_uses_rounded_ms(verify_at: float, expect_press: bool):
    def lag_to(key, now):
        if key == 'k' and now[0] >= 1.097:
            now[0] = verify_at
        return True

    h = _make_harness(
        guard=GuardPlan(control='k', hold_ms=120, earliest_ms=180, latest_ms=65),
        verify_hook=lag_to,
    )
    h.tick(1.095, 101, 1.094)
    # captured=1.0004 -> contact=1.1644 -> due=1.0974, end=1.0994
    app = h.offer(captured=1.0004)
    assert app is not None and app.end == pytest.approx(1.0994)

    h.tick(1.098, 101, 1.094)
    h.tick(1.107, 102, 1.106)
    h.short.guard_journal.sync_dispatched()
    trial = h.short.history[-1]
    opp = h.short.opportunities[-1]
    guard_downs = [e for e in h.edges if e[3] == 'timed_guard' and e[2] and e[1] == 'k']
    if expect_press:
        assert len(guard_downs) == 1 and guard_downs[0][0] == pytest.approx(1.0994)
        assert opp['lifecycle'] == 'executed' and opp['pressed'] is True
    else:
        assert guard_downs == []
        assert h.writer.chunks.reflex is None
        assert trial['state'] == 'expired' and trial['presses'] == {}
        assert opp['lifecycle'] == 'dispatched_unpressed' and opp['pressed'] is False


def test_companion_press_never_masquerades_as_primary_and_releases_when_primary_misses():
    def lag_primary(key, now):
        if key == 'k' and now[0] >= 1.097:
            now[0] += 0.003  # 1.098 -> 1.101 (> end 1.099)
        return True

    h = _make_harness(
        guard=GuardPlan(control='k', companion='d', hold_ms=120, earliest_ms=180, latest_ms=65),
        verify_hook=lag_primary,
    )
    h.tick(1.095, 101, 1.094)
    app = h.offer()
    assert app is not None and app.end == pytest.approx(1.099)

    h.tick(1.098, 101, 1.094)
    # Companion 'd' pressed in-window, primary 'k' blocked at 1.101, and 'd' released cleanly!
    assert ('k', True) not in [(k, d) for _, k, d, _ in h.edges]
    assert ('d', True) in [(k, d) for _, k, d, _ in h.edges]
    assert ('d', False) in [(k, d) for _, k, d, _ in h.edges]
    assert h.writer.down == set()
    assert h.writer.chunks.reflex is None

    h.tick(1.107, 102, 1.106)
    h.short.guard_journal.sync_dispatched()
    trial = h.short.history[-1]
    opp = h.short.opportunities[-1]
    assert trial['state'] == 'expired'
    assert trial['primary_presses'] == {}
    assert opp['pressed'] is False and opp['lifecycle'] == 'dispatched_unpressed'
    assert [e for e in h.edges if e[1] == 'k' and e[2]] == []


def test_companion_with_held_primary_retrigger_past_deadline_blocks_and_releases_companion():
    base = ActionChunk(steps=[ChunkAction(control='k', duration_ms=120)])
    h = _make_harness(
        guard=GuardPlan(control='k', companion='d', hold_ms=120, earliest_ms=180, latest_ms=65),
        drive=Drive(view='pan', keys=[], chunk=base),
    )
    h.tick(1.095, 101, 1.094)
    assert 'k' in h.writer.down
    h.offer()
    # At 1.098: 'k' releases for retrigger, companion 'd' presses in-window.
    h.tick(1.098, 101, 1.094)
    assert 'k' not in h.writer.down and 'd' in h.writer.down
    # At 1.100 (> 1.099): guard expires, 'd' releases, base chunk resumes 'k' (not timed_guard).
    h.tick(1.100, 102, 1.099)
    h.short.guard_journal.sync_dispatched()
    assert 'd' not in h.writer.down and h.writer.chunks.reflex is None
    assert [e for e in h.edges if e[3] == 'timed_guard' and e[1] == 'k' and e[2]] == []
    assert h.short.history[-1]['state'] == 'expired'
    assert h.short.opportunities[-1]['lifecycle'] == 'dispatched_unpressed'


def test_in_window_hold_and_multibeat_followup_not_truncated_while_overdue_multibeat_expires():
    # 1. Single-beat started at exact end=1.099 keeps holding for full 120ms through 1.218.
    h = _make_harness(guard=GuardPlan(control='k', hold_ms=120, earliest_ms=180, latest_ms=65))
    h.tick(1.095, 101, 1.094)
    h.offer()
    h.tick(1.099, 101, 1.094)
    assert h.writer.down == {'k'} and h.writer.chunks.reflex is not None
    h.tick(1.160, 102, 1.159)
    assert h.writer.down == {'k'} and h.writer.chunks.reflex is not None
    h.tick(1.225, 103, 1.224)
    assert h.writer.down == set() and h.short.history[-1]['state'] == 'finished'
    assert h.short.opportunities[-1]['lifecycle'] == 'executed'

    # 2. Multi-beat counter started in-window fires beat 1 ('r') well past first_press_deadline.
    counter = MoveCounter(
        beats=[
            CounterBeat(control='k', companion='d', hold_ms=60),
            CounterBeat(control='r', at_ms=100, hold_ms=60),
        ],
        earliest_ms=180, latest_ms=65, authorized=True,
    )
    h2 = _make_harness(guard=GuardPlan(control='k', hold_ms=120, earliest_ms=180, latest_ms=65))
    h2.tick(1.095, 101, 1.094)
    h2.offer(counter=counter)
    h2.tick(1.099, 101, 1.094)
    assert h2.writer.down == {'d', 'k'}
    h2.tick(1.170, 102, 1.169)
    h2.tick(1.205, 103, 1.204)
    assert h2.writer.down == {'r'}
    assert h2.short.history[-1]['primary_beats'] == [0, 1]
    assert h2.short.opportunities[-1]['lifecycle'] == 'executed'

    # 3. Multi-beat counter whose beat 0 misses deadline in verify_reflex expires completely (no beat 1!).
    def lag_k(key, now):
        if key == 'k' and now[0] >= 1.097:
            now[0] += 0.003
        return True

    h3 = _make_harness(
        guard=GuardPlan(control='k', hold_ms=120, earliest_ms=180, latest_ms=65),
        verify_hook=lag_k,
    )
    h3.tick(1.095, 101, 1.094)
    h3.offer(counter=counter)
    h3.tick(1.098, 101, 1.094)
    assert h3.writer.chunks.reflex is None and h3.writer.down == set()
    h3.tick(1.205, 102, 1.204)
    assert [e for e in h3.edges if e[1] in ('k', 'r') and e[2]] == []
    assert h3.short.history[-1]['state'] == 'expired'
    assert h3.short.opportunities[-1]['lifecycle'] == 'dispatched_unpressed'


def test_fallback_guard_enforces_same_physical_deadline():
    def lag_fallback_primary(key, now):
        if key == 'r' and now[0] >= 1.097:
            now[0] += 0.003
        return True

    guard = GuardPlan(
        control='k', hold_ms=120, earliest_ms=180, latest_ms=65,
        fallback=GuardFallback(control='r', companion='d', hold_ms=100),
    )
    h = _make_harness(guard=guard, verify_hook=lag_fallback_primary)
    h.tick(1.095, 101, 1.094)
    h.short.state_reading = (h.writer.control_epoch, 1.095, frozenset({'k'}))
    h.offer()
    h.tick(1.098, 101, 1.094)
    h.tick(1.107, 102, 1.106)
    h.short.guard_journal.sync_dispatched()
    trial = h.short.history[-1]
    opp = h.short.opportunities[-1]
    assert trial.get('used_fallback') is True
    assert trial['state'] == 'expired' and trial['primary_presses'] == {}
    assert opp['pressed'] is False and opp['lifecycle'] == 'dispatched_unpressed'
    assert h.writer.down == set() and h.writer.chunks.reflex is None
    assert [e for e in h.edges if e[1] == 'r' and e[2]] == []


def test_occupied_partner_and_delayed_recovery_never_backfill_past_deadline():
    # 1. Partner occupies 'k' through deadline, then frees 'k' at 1.101 -> expires, zero late press.
    busy = [True]
    player = NS(
        shared_state=lambda: (0, frozenset()),
        held_controls=lambda: frozenset(),
        take_events=lambda: (),
    )

    def verify_busy(key, now):
        if key == 'k' and busy[0]:
            return False
        return True

    h = _make_harness(
        guard=GuardPlan(control='k', hold_ms=120, earliest_ms=180, latest_ms=65),
        verify_hook=verify_busy,
        partner_player=player,
    )
    h.tick(1.095, 101, 1.094)
    h.offer()
    h.tick(1.098, 101, 1.094)
    assert h.short.history[-1].get('yielded') == {'k': 'occupied'}
    busy[0] = False
    h.tick(1.101, 102, 1.100)
    h.short.guard_journal.sync_dispatched()
    assert h.writer.chunks.reflex is None
    assert h.edges == []
    assert h.short.history[-1]['state'] == 'expired'
    assert h.short.opportunities[-1]['lifecycle'] == 'dispatched_unpressed'

    # 2. Focus loss (suspend) after retrigger release, returning at 1.105 > 1.099 -> no late press.
    base = ActionChunk(steps=[ChunkAction(control='k', duration_ms=120)])
    h2 = _make_harness(
        guard=GuardPlan(control='k', hold_ms=120, earliest_ms=180, latest_ms=65),
        drive=Drive(view='pan', keys=[], chunk=base),
    )
    h2.tick(1.095, 101, 1.094)
    h2.offer()
    h2.tick(1.098, 101, 1.094)
    h2.writer.suspend(1.0985)
    h2.tick(1.105, 102, 1.104)
    h2.short.guard_journal.sync_dispatched()
    assert [e for e in h2.edges if e[3] == 'timed_guard' and e[1] == 'k' and e[2]] == []
    assert h2.short.history[-1]['state'] == 'expired'
    assert h2.short.opportunities[-1]['lifecycle'] == 'dispatched_unpressed'


def test_unrelated_baseline_keys_new_policy_and_visual_cues_unaffected_after_expiry():
    # 1. Baseline 'a' resumes cleanly after guard expires in verify_reflex; new policy admits immediately.
    def lag_k(key, now):
        if key == 'k' and now[0] >= 1.097:
            now[0] += 0.003
        return True

    h = _make_harness(
        guard=GuardPlan(control='k', hold_ms=120, earliest_ms=180, latest_ms=65),
        drive=Drive(view='pan', keys=['a']),
        verify_hook=lag_k,
    )
    h.tick(1.095, 101, 1.094)
    assert h.writer.down == {'a'}
    h.offer()
    h.tick(1.098, 101, 1.094)
    assert h.writer.chunks.reflex is None
    assert [e for e in h.edges if e[1] == 'k' and e[2]] == []

    # Next tick resumes baseline 'a' without being blocked by the expired guard.
    h.tick(1.107, 102, 1.106)
    assert 'a' in h.writer.down

    # New policy gen=4 with base chunk admits cleanly right after an expired guard.
    h.short.publish(4, None)
    h.writer.pending = (4, Drive(view='pan', keys=[], chunk=ActionChunk(steps=[ChunkAction(control='r', duration_ms=80)])))
    h.tick(1.120, 103, 1.119, generation=4)
    assert 'r' in h.writer.down and h.writer.chunks.base is not None

    # 2. Normal visual ColorCue has no first_press_deadline and still fires normally even after verify lag.
    cue = dict(region=AREA, hue=120, control='a', rise=0.2, cooldown_ms=200)
    h2 = _make_harness(
        guard=GuardPlan(control='k', hold_ms=120, earliest_ms=180, latest_ms=65),
        drive=Drive(view='pan', keys=[], cues=[cue]),
        verify_hook=lambda key, now: (now.__setitem__(0, now[0] + 0.005) or True),
    )
    h2.tick(1.095, 101, 1.094, cue_edges=(CueEdge(0),))
    assert 'a' in h2.writer.down and h2.writer.chunks.reflex is not None
    assert h2.writer.chunks.reflex.first_press_deadline is None
