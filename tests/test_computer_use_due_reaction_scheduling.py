"""Offline regressions for due short-horizon reaction scheduling on same-frame wakeups."""
from __future__ import annotations

from threading import Event, Thread
from time import perf_counter
from types import SimpleNamespace as NS
from unittest.mock import patch

import pytest

from src.computer_use.realtime import engine as engine_mod
from src.computer_use.realtime.action_space import ActionChunk, ChunkAction
from src.computer_use.realtime.color_cues import CueEdge
from src.computer_use.realtime.drive import Drive, DriveMatch, DriveScheduler
from src.computer_use.realtime.engine import ReflexEngine
from src.computer_use.realtime.horizon_contracts import WRITER_TICK_MS
from src.computer_use.realtime.key_prompt import Watch
from src.computer_use.realtime.move_clock import Forecast, GuardPlan, Move
from src.computer_use.realtime.navigation import NavigationScheduler
from src.computer_use.realtime.policy import Box, Policy, Signal, Tuning
from src.computer_use.realtime.scheduler import Scheduler
from src.computer_use.realtime.short_horizon import ShortHorizon
from src.computer_use.realtime.visual_pattern import Rectangle
from src.computer_use.timed_input import Edge


AREA = Box(x=0, y=0, width=24, height=24)


def _make_harness(*, guard_slack_ms: int = 2, drive: Drive | None = None,
                  allow_prompt: bool = False, on_loss: ActionChunk | None = None,
                  clock_start: float = 1.0):
    now = [clock_start]
    edges: list[tuple[float, str, bool]] = []
    device = NS(
        verify_reflex=lambda *args: True,
        check=lambda: None,
        reflex_edge=lambda key, down: edges.append((now[0], key, down)),
    )
    scope = NS(max_ms=None, area=AREA, controls=['w', 'a', 'd', 'k', 'r', 'mouse_right'])
    writer = DriveScheduler(device, NS(dispatched=lambda *args: None), 0.0, scope, clock=lambda: now[0])
    short = writer.short = ShortHorizon(frozenset(), scope.controls, lambda *args: None)
    guard = GuardPlan(
        control='mouse_right', hold_ms=120, earliest_ms=180, latest_ms=67 - guard_slack_ms,
    )
    short.publish(3, None, guard=guard, allow_prompt=allow_prompt, on_loss=on_loss)
    writer.pending = (3, drive if drive is not None else Drive(view='pan', keys=[]))

    def tick(t: float, seq: int, capture: float, *, generation: int = 3,
             tuning: Tuning | None = None, cue_edges: tuple[CueEdge, ...] = (),
             offset: float | None = None, signal_none: bool = False):
        now[0] = t
        if signal_none:
            writer.tick(None, 1, tuning or Tuning(), lambda: False)
            return
        match = DriveMatch(
            score=1.0, x=0, y=0, scale=1.0, anchor_score=1.0,
            generation=generation, offset=offset, cue_edges=cue_edges,
        )
        sig = Signal(
            revision=1, seq=seq, captured=capture, arrived=capture,
            since=1.0, streak=2, match=match, controls=(),
        )
        writer.tick(sig, 1, tuning or Tuning(), lambda: False)

    def offer(frame: int = 99, ms: int = 1000, contact_ms: int = 1164,
              captured: float = 1.0, age_ms: int = 97, move_num: int = 3):
        short.offer_contact(
            Forecast(move_num, frame, ms, contact_ms, 0.8, 1.0, False),
            Move.model_construct(number=move_num, name=f'move_{move_num}', prefixes=[]),
            3, captured, writer.control_epoch, age_ms=age_ms,
        )
        return short.appointment

    return NS(writer=writer, short=short, edges=edges, now=now, tick=tick, offer=offer)


@pytest.mark.parametrize('slack_ms', [2, 3])
def test_same_frame_due_appointment_published_after_tick_dispatches_once_without_early_press(slack_ms: int):
    h = _make_harness(guard_slack_ms=slack_ms)
    h.tick(1.095, 101, 1.094)
    beat = 1.095 + WRITER_TICK_MS / 1000
    assert h.writer.next_deadline == pytest.approx(beat)

    app = h.offer()
    assert app is not None and app.due == pytest.approx(1.097)
    assert app.end == pytest.approx(1.097 + slack_ms / 1000)
    # Next wakeup immediately tightens from the 8ms beat (1.103) to appointment.due (1.097).
    assert h.writer.next_deadline == pytest.approx(app.due)

    # Wake before due on the same frame: must not press early.
    h.tick(1.0965, 101, 1.094)
    assert h.edges == []
    assert h.short.appointment is app
    assert h.writer.next_deadline == pytest.approx(app.due)

    # Wake inside [due, end] on the same frame: dispatches immediately.
    h.tick(1.098, 101, 1.094)
    assert h.edges == [(1.098, 'mouse_right', True)]
    assert h.short.appointment is None
    assert h.short.history[-1]['state'] == 'active'
    assert h.writer.next_deadline == pytest.approx(1.098 + WRITER_TICK_MS / 1000)

    # Additional same-frame wakeups do not replay the reaction.
    h.tick(1.099, 101, 1.094)
    h.tick(1.100, 101, 1.094)
    assert h.edges == [(1.098, 'mouse_right', True)]
    assert len(h.short.history) == 1


@pytest.mark.parametrize(('slack_ms', 'wake_t', 'expect_press'), [
    (2, 1.101, False),
    (0, 1.098, False),
    (0, 1.097, True),
])
def test_deadline_boundary_never_widens_window_or_fires_late(slack_ms: int, wake_t: float, expect_press: bool):
    h = _make_harness(guard_slack_ms=slack_ms)
    h.tick(1.095, 101, 1.094)
    app = h.offer()
    assert app is not None

    h.tick(wake_t, 101, 1.094)
    if expect_press:
        assert h.edges == [(wake_t, 'mouse_right', True)]
        assert h.short.history[-1]['state'] == 'active'
    else:
        assert h.edges == []
        assert h.short.appointment is None
        assert h.short.history[-1]['state'] == 'late'
    # Subsequent frame tick cannot backfill a late appointment.
    h.tick(1.104, 103, 1.103)
    assert bool(h.edges) is expect_press


def test_appointment_replace_and_cancel_update_next_deadline_and_gate():
    h = _make_harness(guard_slack_ms=2)
    h.tick(1.095, 101, 1.094)
    beat = 1.095 + WRITER_TICK_MS / 1000

    # Schedule #1 due at 1.100 (contact 1.167, available 67, lead 67 -> due 1.100).
    first = h.offer(contact_ms=1167, age_ms=100, move_num=3)
    assert first is not None and first.due == pytest.approx(1.100)
    assert h.writer.next_deadline == pytest.approx(1.100)

    # Replace with earlier #2 due at 1.097.
    second = h.offer(contact_ms=1164, age_ms=97, move_num=4)
    assert second is not None and second.due == pytest.approx(1.097)
    assert h.writer.next_deadline == pytest.approx(1.097)

    # Cancel before due: next_deadline reverts to beat and same-frame wakeup at 1.098 stays gated.
    h.short.apply_tactical_guard(None, frame=101)
    assert h.short.appointment is None
    assert h.writer.next_deadline == pytest.approx(beat)
    h.tick(1.098, 101, 1.094)
    assert h.edges == []
    assert h.writer.last_tick == pytest.approx(1.095)

    # Re-arm and replace before due, then verify replacement fires on time.
    h.short.apply_tactical_guard(
        GuardPlan(control='mouse_right', hold_ms=120, earliest_ms=180, latest_ms=65),
        frame=101,
    )
    first_again = h.offer(contact_ms=1167, age_ms=100, move_num=5)
    assert first_again is not None and h.writer.next_deadline == pytest.approx(1.100)
    replacement = h.offer(contact_ms=1164, age_ms=97, move_num=6)
    assert replacement is not None and h.writer.next_deadline == pytest.approx(1.097)
    h.tick(1.0975, 101, 1.094)
    assert h.edges == [(1.0975, 'mouse_right', True)]
    assert h.short.history[-1]['move'] == 6


def test_same_frame_due_wakeup_preserves_visual_event_dedup():
    cue = dict(region=AREA, hue=120, pattern='left_bar', below=0.5, control='a', cooldown_ms=200)
    h = _make_harness(guard_slack_ms=2, drive=Drive(view='pan', keys=[], cues=[cue]))
    h.tick(1.095, 101, 1.094, cue_edges=(CueEdge(0),), offset=0.1)
    assert h.writer.seen == 1
    assert len(h.writer.chunks.cue_events) == 1
    assert h.edges == [(1.095, 'a', True)]
    visual_count = h.writer.visual.count

    # Publish due guard on same frame 101; waking at 1.098 must not re-run visual cues or seen++.
    h.short.guard = GuardPlan(
        control='mouse_right', hold_ms=120, earliest_ms=180, latest_ms=65, interrupt=True,
    )
    app = h.offer()
    assert app is not None
    h.tick(1.098, 101, 1.094, cue_edges=(CueEdge(0),), offset=0.1)
    assert h.writer.seen == 1
    assert len(h.writer.chunks.cue_events) == 1
    assert h.writer.visual.count == visual_count
    assert h.short.history[-1]['state'] == 'active'
    assert (1.098, 'mouse_right', True) in h.edges


def test_focus_loss_pause_stale_signal_generation_and_release_guards_preserved():
    # 1. Focus loss via suspend() clears next_deadline and blocks dispatch until fresh foreground resumes.
    h = _make_harness(guard_slack_ms=2)
    h.tick(1.095, 101, 1.094)
    h.offer()
    h.writer.suspend(1.096)
    assert h.writer.next_deadline is None
    h.tick(1.098, 101, 1.094, signal_none=True)
    assert h.edges == []
    assert h.writer.next_deadline is None
    # Foreground returns after deadline -> retired late, zero input.
    h.tick(1.101, 102, 1.100)
    assert h.edges == [] and h.short.history[-1]['state'] == 'late'

    # 2. Human pause (tuning.paused=True) blocks dispatch and clears next_deadline.
    h2 = _make_harness(guard_slack_ms=2)
    h2.tick(1.095, 101, 1.094)
    h2.offer()
    h2.tick(1.098, 101, 1.094, tuning=Tuning(paused=True))
    assert h2.edges == [] and h2.writer.next_deadline is None

    # 3. Stale signal (> LIVE_EDGE_MAX_AGE) blocks dispatch and clears next_deadline.
    h3 = _make_harness(guard_slack_ms=2)
    h3.tick(1.095, 101, 1.094)
    h3.offer()
    h3.tick(1.300, 101, 1.094)
    assert h3.edges == [] and h3.writer.next_deadline is None

    # 4. Pending policy or generation mismatch does not pull next_deadline or wake early.
    h4 = _make_harness(guard_slack_ms=2)
    h4.tick(1.095, 101, 1.094)
    h4.offer()
    h4.writer.pending = (4, Drive(view='pan', keys=[]))
    assert h4.writer.next_deadline == pytest.approx(1.095 + WRITER_TICK_MS / 1000)
    h4.tick(1.098, 101, 1.094)
    assert h4.edges == [] and h4.short.appointment is not None
    h4.writer.pending = None
    h4.tick(1.098, 101, 1.094, generation=2)
    assert h4.edges == [] and h4.short.appointment is not None

    # 5. release() sets control_epoch and clears next_deadline.
    h5 = _make_harness(guard_slack_ms=2)
    h5.tick(1.095, 101, 1.094)
    h5.offer()
    h5.writer.release()
    assert h5.writer.next_deadline is None


def test_immediate_short_horizon_prompt_and_pending_dispatch_without_waiting_full_beat():
    # Key prompt published after seq101 tick dispatches on next same-frame wakeup.
    h = _make_harness(allow_prompt=True)
    h.tick(1.095, 101, 1.094)
    watch = Watch('k', Rectangle(left=0, top=0, right=20, bottom=20), 90, 11)
    hit = NS(watch=watch, onset=100, center=(10, 10), score=0.9, margin=0.2)
    sample = NS(frame=101, ms=1094, policy=3)
    h.short.offer_prompt(hit, sample, 1.094, h.writer.control_epoch)
    assert h.writer.next_deadline == pytest.approx(1.094)
    h.tick(1.096, 101, 1.094)
    assert h.edges == [(1.096, 'k', True)]
    assert h.short.prompt is None
    assert h.writer.next_deadline == pytest.approx(1.096 + WRITER_TICK_MS / 1000)

    # Confirmed-loss pending reading published after seq101 tick also dispatches immediately.
    on_loss = ActionChunk(steps=[ChunkAction(control='r', duration_ms=100)])
    h2 = _make_harness(on_loss=on_loss)
    h2.tick(1.095, 101, 1.094)
    h2.short.confirm_loss(101, 3, 1.094, h2.writer.control_epoch, sample_ms=1094)
    assert h2.writer.next_deadline == pytest.approx(1.094)
    h2.tick(1.096, 101, 1.094)
    assert h2.edges == [(1.096, 'r', True)]
    assert h2.short.pending is None
    assert h2.writer.next_deadline == pytest.approx(1.096 + WRITER_TICK_MS / 1000)


def _run_controlled_engine_dispatch(*, mode: str = 'current', pause_ms: float = 0.0,
                                    cancel_before_due: bool = False):
    """Run real ReflexEngine._dispatch on a controlled monotonic clock with positive wait assertions."""
    now, edges, ticks, waits = [1.095], [], [], []
    clock = lambda: now[0]
    device = NS(verify_reflex=lambda *_: True, check=lambda: None,
                reflex_edge=lambda k, down: edges.append((clock(), k, down)))
    scope = NS(max_ms=None, area=AREA, controls=['w', 'a', 'd', 'mouse_right'])
    eng = ReflexEngine(0.112, Tuning(), Event(), frame_age_limit=0.180)
    eng.origin = eng.valid_from = eng.feedback.last = 1.0
    writer = eng.scheduler = DriveScheduler(device, NS(dispatched=lambda *_: None), 1.0, scope, clock=clock)
    short = writer.short = ShortHorizon(frozenset(), scope.controls, lambda *_: None)
    short.publish(3, None, guard=GuardPlan(control='mouse_right', hold_ms=120, earliest_ms=180, latest_ms=65))
    writer.pending = (3, Drive(view='pan', keys=[]))
    match = DriveMatch(score=1.0, x=0, y=0, scale=1.0, anchor_score=1.0, generation=3, offset=None)
    eng.signal = Signal(revision=0, seq=101, captured=1.094, arrived=1.094,
                        since=1.0, streak=2, match=match, controls=())
    orig_tick = writer.tick

    def counting_tick(*args):
        ticks.append(clock())
        if len(ticks) > 100:
            raise AssertionError('busy-wait detected: tick loop did not advance clock')
        return orig_tick(*args)

    writer.tick = counting_tick
    if mode == 'beat_only':
        writer._short_deadline = lambda *_: None

    def wait(duration: float):
        assert 0.0 < duration <= 0.005
        waits.append(duration)
        if len(waits) == 1:
            now[0] = 1.096
            with eng.condition:
                short.offer_contact(Forecast(3, 99, 1000, 1164, 0.8, 1.0, False),
                                    Move.model_construct(number=3, name='controlled', prefixes=[]),
                                    3, 1.0, writer.control_epoch, age_ms=97)
                assert short.appointment is not None and abs(short.appointment.due - 1.097) < 1e-9
                if cancel_before_due:
                    short.apply_tactical_guard(None, frame=101)
                eng.condition.notify_all()
            now[0] = round(now[0] + pause_ms / 1000.0, 12)
        else:
            now[0] = round(now[0] + duration, 12)

    with (patch.object(engine_mod, 'perf_counter', clock),
          patch.object(engine_mod, 'sleep', wait),
          patch.object(eng.condition, 'wait', wait)):
        eng._dispatch(device, False)
    history = [dict(h) for h in short.history]
    writer.release()
    return NS(edges=edges, ticks=ticks, waits=waits, history=history)


@pytest.mark.parametrize(('mode', 'pause_ms', 'expect_press_ms', 'expect_state'), [
    ('current', 0.0, [1097.0], 'active'),   # Narrow [1097, 1099] fires right at due (before 1103 beat)
    ('current', 3.0, [1099.0], 'active'),   # Exact boundary wakeup at end=1099 still fires
    ('current', 6.0, [], 'late'),           # Late wakeup at 1102 (> 1099) rejects with zero input
    ('beat_only', 0.0, [], 'late'),         # Negative control: 8ms beat alone misses [1097, 1099]
])
def test_controlled_clock_reflex_engine_dispatch_distinguishes_due_beat_only_and_late_wake(
    mode: str, pause_ms: float, expect_press_ms: list[float], expect_state: str,
):
    res = _run_controlled_engine_dispatch(mode=mode, pause_ms=pause_ms)
    assert len(res.ticks) == len(res.waits) and len(res.history) == 1
    assert [round(t * 1000, 4) for t, _, down in res.edges if down] == expect_press_ms
    assert res.history[0]['state'] == expect_state
    if mode == 'current' and pause_ms == 0.0:
        cancelled = _run_controlled_engine_dispatch(mode='current', pause_ms=0.0, cancel_before_due=True)
        assert cancelled.edges == [] and cancelled.history == [] and len(cancelled.ticks) == len(cancelled.waits)


def test_real_clock_reflex_engine_dispatches_due_appointment_on_same_signal_without_busy_wait():
    """Verify real perf_counter protocol and truthful in-window/late handling without OS-latency flakiness."""
    edges: list[tuple[float, str, bool]] = []
    first_tick, resolved, ticks = Event(), Event(), [0]
    snapshot: dict[str, object] = {}
    device = NS(verify_reflex=lambda *_: True, check=lambda: None,
                reflex_edge=lambda key, down: edges.append((perf_counter(), key, down)))
    scope = NS(max_ms=None, area=AREA, controls=['w', 'a', 'd', 'mouse_right'])
    eng = ReflexEngine(0.5, Tuning(), Event(), frame_age_limit=0.180)
    origin = eng.origin = eng.valid_from = eng.feedback.last = perf_counter()
    writer = eng.scheduler = DriveScheduler(device, NS(dispatched=lambda *_: None), origin, scope, clock=perf_counter)
    short = writer.short = ShortHorizon(frozenset(), scope.controls, lambda *_: None)
    short.publish(3, None, guard=GuardPlan(control='mouse_right', hold_ms=120, earliest_ms=180, latest_ms=65))
    writer.pending = (3, Drive(view='pan', keys=[]))
    orig_tick = writer.tick

    def counting_tick(*args, **kwargs):
        ticks[0] += 1
        res = orig_tick(*args, **kwargs)
        if writer.last_seq == 101:
            first_tick.set()
        if short.history and not resolved.is_set():
            entry = short.history[-1]
            snapshot.update(
                resolved_at=perf_counter(),
                state=entry['state'],
                presses=dict(entry['presses']),
                edges=tuple(edges),
                ticks=ticks[0],
            )
            resolved.set()
        return res

    writer.tick = counting_tick
    match = DriveMatch(score=1.0, x=0, y=0, scale=1.0, anchor_score=1.0, generation=3, offset=None)
    t_cap = perf_counter()
    eng.signal = Signal(revision=0, seq=101, captured=t_cap, arrived=t_cap,
                        since=origin, streak=2, match=match, controls=())
    worker = Thread(target=eng._dispatch, args=(device, False), daemon=True)
    worker.start()
    try:
        assert first_tick.wait(1.0)
        with eng.condition:
            beat = writer._beat_deadline
            assert beat is not None and beat >= origin
            # Narrow 2ms window strictly before the 8ms beat (due = beat - 5ms, end = beat - 3ms).
            target_due = beat - 0.005
            short.offer_contact(Forecast(3, 99, 1000, 1164, 0.8, 1.0, False),
                                Move.model_construct(number=3, name='real_clock_move', prefixes=[]),
                                3, target_due - 0.097, writer.control_epoch, age_ms=97)
            app = short.appointment
            assert app is not None and app.due < beat and app.end < beat
            app_due, app_end = app.due, app.end
            # Exact tolerance (default pytest.approx rel=1e-6 scales with perf_counter uptime).
            # Immediately fails if _short_deadline is disabled (beat-only would stay at `beat`).
            assert abs(writer.next_deadline - app_due) < 1e-9
            eng.condition.notify_all()
        assert resolved.wait(1.0)
        resolved_at = snapshot['resolved_at']
        state = snapshot['state']
        presses = snapshot['presses']
        observed = snapshot['edges']
        tick_count = snapshot['ticks']
        if state in ('late', 'expired'):
            assert resolved_at > app_end and not observed and presses == {}
        else:
            assert state in ('active', 'finished')
            assert len(observed) == 1 and observed[0][1:] == ('mouse_right', True)
            assert app_due <= observed[0][0] <= app_end and presses == {'mouse_right': 1}
        assert tick_count < 80
    finally:
        eng.token.trigger('done')
        eng._wake()
        worker.join(timeout=1.0)
        writer.release()
    assert not worker.is_alive()

    # Cross-scheduler clock protocol parity: all Controllers expose monotonic perf_counter deadlines.
    nav = NavigationScheduler([Edge(10, 0, 'w', True)], device, NS(dispatched=lambda *_: None), origin, clock=perf_counter)
    nav.started = origin
    assert abs(nav.next_deadline - (origin + 0.010)) < 1e-9
    sched = Scheduler(Policy.model_construct(control='mouse_right', search=AREA, approach=None),
                      device, NS(dispatched=lambda *_: None), origin, clock=perf_counter)
    assert sched.next_deadline is None
