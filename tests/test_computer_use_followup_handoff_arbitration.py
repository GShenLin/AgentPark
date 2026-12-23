"""Offline regressions for pre-sampling parent transfer, policy/base continuity, and intra-tick player races."""
from __future__ import annotations

from types import SimpleNamespace as NS

import pytest

from src.computer_use.fast_actor.learning.recording import Episode
from src.computer_use.realtime.color_cues import ColorCue, CueEdge
from src.computer_use.realtime.directions import STANDARD
from src.computer_use.realtime.drive import DriveScheduler
from src.computer_use.realtime.drive_contracts import Drive, DriveMatch
from src.computer_use.realtime.horizon_contracts import WRITER_TICK_MS
from src.computer_use.realtime.interception import Intercept
from src.computer_use.realtime.policy import Box, Signal, Tuning
from src.computer_use.realtime.trajectory import Motion, Movement

_CONTROLS = ('a', 'd', 'w', 's', 'q', 'e', 'f', 'k', 'mouse_right', 'mouse_left')
_REGION = Box(x=0, y=0, width=24, height=24)


def _simulate(*, policy_extra: str | None = None, follow_ctrl: str = 'e', preempt: bool = False,
              intercept_key: str = 'q', transfer_at: int | None = 1176, enabled: bool = True,
              unrelated: bool = False, always_button: bool = True, extra_player=None,
              base_chunk: dict | None = None, tail_at: int | None = None,
              shared_state_override=None):
    assert WRITER_TICK_MS == 8
    calls: list[tuple[int, str, str]] = []
    held: set[str] = set()
    ms = 1000
    filter_calls = [0]

    def read_player():
        if shared_state_override is not None:
            return shared_state_override(ms, held)
        return (0, frozenset(held))

    device = NS(
        verify_reflex=lambda k, *a: k not in read_player()[1],
        check=lambda: None,
        relative=lambda dx, dy: None,
        reflex_edge=lambda k, down: calls.append((ms, 'down' if down else 'up', k)),
        relinquish_reflex=lambda k: calls.append((ms, 'transfer', k)),
    )
    inputs = NS(
        dispatched=lambda *a: None,
        relinquish=lambda *a: None,
        player=NS(shared_state=read_player),
    )
    scope = NS(max_ms=None, area=Box(x=0, y=0, width=1280, height=720), controls=list(_CONTROLS))
    ep = Episode((1280, 720), None, (), frozenset(), set(_CONTROLS))
    sh = ep.short
    sh.directions = STANDARD
    writer = DriveScheduler(device, inputs, 0.0, scope, clock=lambda: ms / 1000.0, short=sh)
    orig_filter = writer.partner.filter

    def counted_filter(*args, **kwargs):
        if ms == 1176:
            filter_calls[0] += 1
        return orig_filter(*args, **kwargs)

    writer.partner.filter = counted_filter

    cue = ColorCue(region=_REGION, hue=40, rise=0.2, control='k', hold_ms=60)
    keys = [intercept_key] + ([policy_extra] if policy_extra else [])
    drive = Drive(
        view='pan', keys=keys,
        button='mouse_right' if always_button else None,
        hold_ms=56, interval_ms=108, cues=[cue], chunk=base_chunk,
    )
    drive.authorize(scope)
    steps = [dict(control=follow_ctrl, at_ms=0, duration_ms=64)]
    if tail_at is not None:
        steps.append(dict(control='e', at_ms=tail_at, duration_ms=64))
    plan = Intercept(
        x=0.5, y=0.5, radius=0.1, lead_ms=250,
        response=dict(steps=[dict(control='mouse_left' if unrelated else intercept_key, duration_ms=80)]),
        after_clear=dict(steps=steps, preempt_movement=preempt) if enabled else None,
    )
    sh.publish(1, None, intercept=plan, captured_ms=990)
    writer.pending = (1, drive)

    signal = None
    for ms in range(1000, 1361, WRITER_TICK_MS):
        if (ms - 1000) % 16 == 0:
            frame = 1 + (ms - 1000) // 16
            match = DriveMatch(
                score=1.0, x=0, y=0, scale=1.0, anchor_score=1.0, generation=1,
                offset=None, cue_edges=(CueEdge(0),) if frame == 1 else (),
            )
            signal = Signal(
                revision=1, seq=frame, captured=ms / 1000.0, arrived=ms / 1000.0,
                since=1.0, streak=2, match=match, controls=(),
            )
            tracks = () if ms >= 1160 else (Movement(1, ms - 950, 0.092 + (ms - 1000) / 1000.0, 0.5, 1.0, 0.0, 8, 1.0),)
            sample = NS(frame=frame, ms=ms, policy=1, loss=None, level=1.0, motion=Motion((0.0, 0.0, 1.0), tracks))
            sh.observe_motion(sample, ms / 1000.0, writer.control_epoch, metered=True)
        if ms == transfer_at:
            held.add(intercept_key)
        if extra_player is not None:
            start, end, key = extra_player
            if ms == start:
                held.add(key)
            if ms == end:
                held.discard(key)
        writer.tick(signal, 1, Tuning(), lambda: False)
        assert writer.stop_reason is None
    writer.release()

    return NS(
        calls=calls,
        trials=list(sh.history),
        pulses=writer.pulses,
        withheld=list(writer.partner.withheld),
        partner=writer.partner.report(),
        admissions=list(writer.chunks.admissions),
        edges=[(e.ms, e.key, e.down, e.origin, e.prediction_frame) for e in ep.edges],
        filter_calls_1176=filter_calls[0],
    )


@pytest.mark.parametrize(
    ('policy_extra', 'follow_ctrl', 'preempt'),
    [
        ('a', 'd', False),
        ('w', 's', False),
        ('f', 'f', True),
        ('f', 'e', True),
        (None, 'mouse_right', True),
        ('a', 'mouse_right', True),
    ],
)
def test_cancelled_followup_matches_without_followup_for_arbitration_and_preemption(
    policy_extra, follow_ctrl, preempt,
):
    actual = _simulate(policy_extra=policy_extra, follow_ctrl=follow_ctrl, preempt=preempt, enabled=True)
    ref = _simulate(policy_extra=policy_extra, follow_ctrl=follow_ctrl, preempt=preempt, enabled=False)

    assert actual.filter_calls_1176 == 1
    assert actual.calls == ref.calls
    assert actual.edges == ref.edges
    assert actual.pulses == ref.pulses
    assert actual.withheld == ref.withheld
    assert actual.partner == ref.partner
    assert actual.trials[0] == ref.trials[0]
    assert actual.trials[0]['yielded'] == {'q': 'transferred_to_player'}
    child = actual.trials[1]
    assert child['reason'] == 'after_clear' and child['state'] == 'cancelled'
    assert child['blocked_by'] == 'transferred_to_player' and child['blocked_by_frame'] == 5
    assert not child['presses'] and not child.get('shared_presses') and 'first_press_delay_ms' not in child


@pytest.mark.parametrize(
    ('intercept_key', 'follow_ctrl', 'preempt', 'always_button', 'extra_player'),
    [
        ('q', 'e', True, False, (1176, 1184, 'q')),
        ('mouse_left', 'e', True, False, (1176, 1184, 'mouse_left')),
        ('a', 'd', False, False, (1176, 1184, 'a')),
        ('q', 'e', True, True, (1176, 1184, 'mouse_right')),
        ('q', 'mouse_right', True, True, (1176, 1184, 'mouse_right')),
        ('q', 'e', False, True, (1176, 1184, 'e')),
    ],
)
def test_short_player_handoff_never_represses_transferred_key_or_pollutes_withheld(
    intercept_key, follow_ctrl, preempt, always_button, extra_player,
):
    actual = _simulate(
        intercept_key=intercept_key, follow_ctrl=follow_ctrl, preempt=preempt,
        always_button=always_button, extra_player=extra_player, enabled=True,
    )
    ref = _simulate(
        intercept_key=intercept_key, follow_ctrl=follow_ctrl, preempt=preempt,
        always_button=always_button, extra_player=extra_player, enabled=False,
    )

    assert actual.filter_calls_1176 == 1
    assert actual.calls == ref.calls
    assert actual.edges == ref.edges
    assert actual.pulses == ref.pulses
    assert actual.withheld == ref.withheld
    assert actual.partner == ref.partner


@pytest.mark.parametrize('key', ['e', 'f', 'mouse_left'])
@pytest.mark.parametrize('at_ms', [0, 22, 30])
def test_cancelled_followup_preserves_independent_base_chunk_clock_and_admission(key, at_ms):
    chunk = dict(steps=[dict(control=key, at_ms=at_ms, duration_ms=100)])
    actual = _simulate(follow_ctrl='e', preempt=False, always_button=False, base_chunk=chunk, enabled=True)
    ref = _simulate(follow_ctrl='e', preempt=False, always_button=False, base_chunk=chunk, enabled=False)

    assert actual.calls == ref.calls
    assert actual.admissions == ref.admissions
    assert actual.admissions[0]['presses'] == {key: 1}
    assert actual.edges == ref.edges
    assert actual.withheld == ref.withheld
    assert actual.trials[1]['state'] == 'cancelled'


def test_started_shared_followup_and_unrelated_transfer_keep_followup_intact():
    started = _simulate(follow_ctrl='mouse_right', preempt=False, transfer_at=1200, tail_at=48)
    assert started.trials[1]['state'] == 'finished'
    assert started.trials[1]['shared_presses'] == {'mouse_right': 1}
    assert started.trials[1]['presses'] == {'e': 1}
    assert [c for c in started.calls if c[2] == 'e' and c[1] == 'down'] == [(1224, 'down', 'e')]

    unrelated = _simulate(follow_ctrl='e', preempt=True, unrelated=True, always_button=False)
    assert unrelated.trials[1]['state'] == 'finished'
    assert unrelated.trials[1]['presses'] == {'e': 1}


def test_intra_tick_player_release_after_pretransfer_never_represses_or_sends_false_up():
    """Player holds 'q' at pre-sampling read #1 of tick 1176, then releases before partner.filter read #2."""
    reads_1176 = [0]

    def racy_player(ms: int, held: set[str]):
        if ms == 1176:
            reads_1176[0] += 1
            return (0, frozenset({'q'})) if reads_1176[0] == 1 else (0, frozenset())
        return (0, frozenset())

    res = _simulate(
        intercept_key='q', follow_ctrl='e', preempt=True, always_button=False,
        transfer_at=None, shared_state_override=racy_player,
    )
    assert res.filter_calls_1176 == 1
    assert [c for c in res.calls if c[1] == 'transfer'] == [(1176, 'transfer', 'q')]
    assert not any(c == (1176, 'up', 'q') for c in res.calls)
    assert not any(c[0] >= 1176 and c[1] == 'down' and c[2] in ('q', 'e') for c in res.calls)
    assert res.withheld == [(1176, 'q', 'player_overlap')]
    assert res.trials[1]['state'] == 'cancelled'


def test_intra_tick_concurrent_unrelated_release_and_new_press_respected_atomically():
    """At tick 1176 read #1 player holds {'q', 'a'}; by read #2 player released 'a' and pressed 'mouse_right'."""
    reads_1176 = [0]

    def racy_player(ms: int, held: set[str]):
        if ms == 1176:
            reads_1176[0] += 1
            if reads_1176[0] == 1:
                return (0, frozenset({'q', 'a'}))
            return (0, frozenset({'q', 'mouse_right'}))
        return (0, frozenset(held))

    res = _simulate(
        policy_extra='a', follow_ctrl='e', preempt=True, always_button=True,
        transfer_at=1176, shared_state_override=racy_player,
    )
    assert res.filter_calls_1176 == 1
    assert [c for c in res.calls if c[1] == 'transfer'] == [(1176, 'transfer', 'q')]
    # 'a' was released by player before read #2, so it stays continuously held without drop/re-press.
    assert not any(c[0] == 1176 and c[2] == 'a' for c in res.calls)
    # Newly pressed 'mouse_right' at read #2 is immediately respected on tick 1176.
    assert not any(c[0] == 1176 and c[1] == 'down' and c[2] == 'mouse_right' for c in res.calls)
    assert res.withheld == [(1176, 'q', 'player_overlap'), (1176, 'mouse_right', 'player_overlap')]
    assert res.trials[1]['state'] == 'cancelled'


def test_intra_tick_late_player_press_between_presampling_and_filter_still_cancels_followup():
    """Player does not hold 'q' at read #1 of tick 1176, then presses 'q' before read #2 (partner.filter)."""
    reads_1176 = [0]

    def racy_player(ms: int, held: set[str]):
        if ms == 1176:
            reads_1176[0] += 1
            return (0, frozenset()) if reads_1176[0] == 1 else (0, frozenset({'q'}))
        return (0, frozenset(held))

    res = _simulate(
        follow_ctrl='e', preempt=False, always_button=False,
        transfer_at=1184, shared_state_override=racy_player,
    )
    assert [c for c in res.calls if c[1] == 'transfer'] == [(1176, 'transfer', 'q')]
    assert not any(c == (1176, 'up', 'q') for c in res.calls)
    assert not any(c[2] == 'e' for c in res.calls)
    assert res.trials[0]['yielded'] == {'q': 'transferred_to_player'}
    assert res.trials[1]['state'] == 'cancelled'
    assert res.trials[1]['blocked_by'] == 'transferred_to_player'
