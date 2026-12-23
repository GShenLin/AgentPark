"""Offline regressions for shared Drive.button cycle preservation and late intra-tick parent handoff."""
from __future__ import annotations

from types import SimpleNamespace as NS

import pytest

from src.computer_use.contracts import ControlBusy
from src.computer_use.fast_actor.learning.recording import Episode
from src.computer_use.realtime.bar_state import BarReading
from src.computer_use.realtime.color_cues import ColorCue, CueEdge
from src.computer_use.realtime.directions import STANDARD
from src.computer_use.realtime.drive import DriveScheduler
from src.computer_use.realtime.drive_contracts import Drive, DriveMatch
from src.computer_use.realtime.horizon_contracts import WRITER_TICK_MS
from src.computer_use.realtime.interception import Intercept
from src.computer_use.realtime.policy import Box, Signal, Tuning
from src.computer_use.realtime.trajectory import Motion, Movement

_CONTROLS = ('a', 'd', 'w', 's', 'q', 'e', 'f', 'k', 'mouse_right', 'mouse_left')
_TARGET = 1176


def _replay(enabled: bool, *, late: bool = False, parent: str = 'q', button: str | None = None,
            hold: int = 56, interval: int = 108, child: str = 'e', preempt: bool = True,
            extra: str | None = None, base: tuple[str, int] | None = None, other_held: str | None = None,
            span: int = 8, fault: str | None = None, resource: str | None = None,
            delay: int = 0, end: int = 1496):
    assert WRITER_TICK_MS == 8
    ms = 1000
    reads, checks, calls, attempts = [], [], [], []
    filter_count = 0
    player_now: frozenset[str] = frozenset()

    def state():
        nonlocal player_now
        if ms == _TARGET:
            early = late and not reads and filter_count == 0
            player_now = frozenset() if early else frozenset(k for k in (parent, other_held) if k)
            reads.append((len(reads) + 1, filter_count, sorted(player_now)))
        elif _TARGET < ms < _TARGET + span:
            player_now = frozenset({parent})
        else:
            player_now = frozenset()
        return (int(bool(player_now)) if ms < _TARGET + span else 2, player_now)

    def verify(key, area, source):
        ok = key not in player_now and not (ms == _TARGET and fault == 'denied' and key == button)
        checks.append((ms, key, ok))
        return ok

    def edge(key, down):
        if down:
            assert checks[-1] == (ms, key, True)
            attempts.append((ms, key))
            if ms == _TARGET and fault == 'busy' and key == button:
                raise ControlBusy('simulated occupation')
        calls.append((ms, 'down' if down else 'up', key))

    device = NS(
        verify_reflex=verify,
        check=lambda: None,
        relative=lambda dx, dy: None,
        reflex_edge=edge,
        relinquish_reflex=lambda key: calls.append((ms, 'transfer', key)),
    )
    inputs = NS(
        dispatched=lambda *a: None,
        relinquish=lambda *a: None,
        player=NS(shared_state=state),
    )
    scope = NS(max_ms=None, area=Box(x=0, y=0, width=1280, height=720), controls=list(_CONTROLS))
    ep = Episode((1280, 720), None, (), frozenset(), set(_CONTROLS))
    sh = ep.short
    sh.directions = STANDARD
    writer = DriveScheduler(device, inputs, 0.0, scope, clock=lambda: ms / 1000.0, short=sh)
    orig_filter = writer.partner.filter

    def count_filter(*args, **kwargs):
        nonlocal filter_count
        if ms == _TARGET:
            filter_count += 1
        return orig_filter(*args, **kwargs)

    writer.partner.filter = count_filter

    keys = ([] if parent == button else [parent]) + ([extra] if extra else [])
    chunk = dict(steps=[dict(control=base[0], at_ms=base[1], duration_ms=100)]) if base else None
    cue = ColorCue(region=Box(x=0, y=0, width=24, height=24), hue=40, rise=0.2, control='k', hold_ms=60)
    drive = Drive(view='pan', keys=keys, button=button, hold_ms=hold, interval_ms=interval, cues=[cue], chunk=chunk)
    drive.authorize(scope)
    follow = dict(steps=[dict(control=child, at_ms=delay, duration_ms=64)], preempt_movement=preempt)
    plan = Intercept(
        x=0.5, y=0.5, radius=0.1, lead_ms=250,
        response=dict(steps=[dict(control=parent, duration_ms=80)]),
        after_clear=follow if enabled else None,
    )
    sh.publish(1, None, intercept=plan, captured_ms=990)
    writer.pending = (1, drive)

    signal = None
    for ms in range(1000, end + 1, WRITER_TICK_MS):
        if (ms - 1000) % 16 == 0:
            frame = 1 + (ms - 1000) // 16
            resources = ()
            if resource and ms == _TARGET:
                resources = (BarReading(0, (0, 0, 24, 24), 0, 'empty', (resource,)),)
            match = DriveMatch(
                score=1.0, x=0, y=0, scale=1.0, anchor_score=1.0, generation=1,
                offset=None, cue_edges=(CueEdge(0),) if frame == 1 else (), resources=resources,
            )
            signal = Signal(
                revision=1, seq=frame, captured=ms / 1000.0, arrived=ms / 1000.0,
                since=1.0, streak=2, match=match, controls=(),
            )
            tracks = () if ms >= 1160 else (Movement(1, ms - 950, 0.092 + (ms - 1000) / 1000.0, 0.5, 1.0, 0.0, 8, 1.0),)
            sample = NS(frame=frame, ms=ms, policy=1, loss=None, level=1.0, motion=Motion((0.0, 0.0, 1.0), tracks))
            sh.observe_motion(sample, ms / 1000.0, writer.control_epoch, metered=True)
        writer.tick(signal, 1, Tuning(), lambda: False)
        assert writer.stop_reason is None
    writer.release()

    before = writer.trials_at(12, through_ms=_TARGET - 1)
    during = writer.trials_at(12, through_ms=_TARGET)
    assert len(before) == 1 and not before[0].get('yielded')
    assert during[0]['yielded'] == {parent: 'transferred_to_player'}
    assert filter_count == 1
    assert [row for row in calls if row[1] == 'transfer'] == [(_TARGET, 'transfer', parent)]
    if enabled:
        child_ev = sh.history[1]
        assert child_ev['state'] == 'cancelled' and child_ev['blocked_by'] == 'transferred_to_player'
        assert child_ev['blocked_by_frame'] == child_ev['response_frame'] == 5
        assert not (child_ev['presses'] or child_ev.get('shared_presses') or child_ev.get('yielded'))
        assert 'first_press_delay_ms' not in child_ev

    return NS(
        reads=reads, calls=calls, checks=checks, attempts=attempts, pulses=writer.pulses,
        admissions=list(writer.chunks.admissions), suppressed=writer.suppressed,
        blocked_since_review=sorted(writer._blocked_since_review),
        withheld=list(writer.partner.withheld), partner=writer.partner.report(),
        receipt=sh.receipts[1].report(), trials=list(sh.history),
        edges=[(e.ms, e.key, e.down, e.origin, e.prediction_frame) for e in ep.edges],
    )


def _assert_matches_peer(actual, peer):
    assert actual.trials[0] == peer.trials[0]
    for field in (
        'calls', 'checks', 'attempts', 'pulses', 'admissions', 'suppressed',
        'blocked_since_review', 'withheld', 'partner', 'receipt', 'edges',
    ):
        assert getattr(actual, field) == getattr(peer, field), field


@pytest.mark.parametrize('button', ['mouse_left', 'mouse_right'])
@pytest.mark.parametrize(
    ('hold', 'interval', 'preempt', 'delay', 'expect_pulses', 'expect_withheld'),
    [
        (106, 110, True, 0, 4, []),
        (110, 111, True, 0, 4, []),
        (110, 111, False, 0, 4, []),
        (110, 113, True, 0, 4, []),
        (120, 200, True, 0, 3, [(_TARGET, 'BTN', 'player_overlap')]),
        (140, 240, True, 0, 2, [(_TARGET, 'BTN', 'player_overlap')]),
        (140, 240, True, 40, 2, [(_TARGET, 'BTN', 'player_overlap')]),
    ],
)
def test_stable_button_handoff_preserves_tick_start_cycle_eligibility(
    button, hold, interval, preempt, delay, expect_pulses, expect_withheld,
):
    actual = _replay(True, parent=button, button=button, hold=hold, interval=interval, preempt=preempt, delay=delay)
    peer = _replay(False, parent=button, button=button, hold=hold, interval=interval, preempt=preempt, delay=delay)
    _assert_matches_peer(actual, peer)
    assert actual.pulses == expect_pulses
    expected_w = [(ms, button if k == 'BTN' else k, r) for ms, k, r in expect_withheld]
    assert actual.withheld == expected_w


@pytest.mark.parametrize(
    'kwargs',
    [
        dict(),
        dict(parent='mouse_left'),
        dict(parent='a', child='d', preempt=False),
        dict(extra='a', child='d', preempt=False),
        dict(extra='w', child='s', preempt=False),
        dict(extra='f', child='f'),
        dict(button='mouse_right'),
        dict(button='mouse_right', other_held='mouse_right'),
        dict(button='mouse_right', child='mouse_right', other_held='mouse_right'),
        dict(other_held='e', preempt=False),
        dict(button='mouse_right', fault='busy'),
        dict(button='mouse_right', fault='denied'),
        dict(button='mouse_right', resource='mouse_right'),
        dict(preempt=False),
        dict(delay=40),
        dict(span=32),
    ],
)
def test_late_intra_tick_handoff_resolves_before_filter_commit_and_matches_peer(kwargs):
    actual = _replay(True, late=True, **kwargs)
    peer = _replay(False, late=True, **kwargs)
    assert not actual.reads[0][2] and actual.reads[1][2] == peer.reads[0][2]
    _assert_matches_peer(actual, peer)


@pytest.mark.parametrize('key', ['e', 'f', 'mouse_left'])
@pytest.mark.parametrize('at_ms', [0, 22, 30])
def test_late_intra_tick_handoff_preserves_independent_base_chunk_continuity(key, at_ms):
    actual = _replay(True, late=True, preempt=False, base=(key, at_ms))
    peer = _replay(False, late=True, preempt=False, base=(key, at_ms))
    assert not actual.reads[0][2] and actual.reads[1][2] == peer.reads[0][2]
    _assert_matches_peer(actual, peer)
    assert actual.admissions[0]['presses'] == {key: 1}
