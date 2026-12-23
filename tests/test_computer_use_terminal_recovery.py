"""Portable offline regressions for confirmed terminal-screen recovery ('exited') transitions.

Covers the reverse R196 failure class: leaving a latched terminal screen autonomously back into
gameplay must retire stale pre-recovery active/pending/in-flight actions and wake re-observation
without hardcoding keys, relaxing visual thresholds, breaking same-frame boundaries, or disturbing
fresh post-recovery plans, human inputs, or independent actions.
"""
from __future__ import annotations

from threading import Condition, Event, Thread
from time import perf_counter
from types import SimpleNamespace as NS

import numpy as np
import pytest

from src.computer_use.fast_actor.learning.recording import Episode
from src.computer_use.fast_actor.learning.tactics import TacticalActor
from src.computer_use.fast_actor.live import Decision
from src.computer_use.fast_actor.live_session import LivePlan
from src.computer_use.fast_actor.terminal_screen import TerminalScreenWatcher, build_terminal_screen
from src.computer_use.realtime.capture import Frame
from src.computer_use.realtime.drive import Drive, DriveMatch
from src.computer_use.realtime.key_prompt import Watch
from src.computer_use.realtime.policy import Box, Signal, Tuning
from src.computer_use.realtime.visual_pattern import Rectangle
from src.runtime_cancellation import CancellationRequested
from tests.test_computer_use_live_cadence import scheduler_fixture
from tests.test_computer_use_terminal_screen_watcher import encode_jpeg, structured_scene


def _sig(seq: int, ts: float, gen: int = 0) -> Signal:
    return Signal(
        revision=1, seq=seq, captured=ts, arrived=ts, since=1.0, streak=2,
        match=DriveMatch(score=1.0, x=0, y=0, scale=1.0, anchor_score=1.0, generation=gen, offset=None), controls=(),
    )


def _commit_exit(
    ep: Episode, writer, engine, *, gameplay: np.ndarray, defeat: np.ndarray,
    enter_frames: tuple[tuple[int, int], ...] = ((10, 1000), (11, 1060), (12, 1120)),
    exit_frames: tuple[tuple[int, int], ...] = ((20, 1200), (21, 1260), (22, 1320)),
    gen: int = 1, prelude: bool = True,
):
    watcher = ep.terminal_screens
    if prelude:
        assert watcher.observe(1, 500, 0, gameplay) is None
    entered = None
    for frame, ms in enter_frames:
        ev = watcher.observe(frame, ms, 0, defeat)
        if ev is not None:
            entered = ev
    assert watcher.is_active is True
    if prelude:
        assert entered is not None and entered.transition == 'entered'
    exited = None
    for frame, ms in exit_frames:
        ev = watcher.observe(frame, ms, 0, gameplay)
        if ev is not None:
            exited = ev
    assert exited is not None and exited.transition == 'exited' and exited.onset_frame == exit_frames[0][0]
    sig = _sig(exited.frame, exited.ms / 1000.0, gen)
    with engine.condition:
        ep.commit_terminal_match_locked(exited, sig, writer, engine, reset_clock=False)
    return exited, sig


@pytest.mark.parametrize('order', ['pending', 'active', 'in_flight'])
def test_confirmed_recovery_retires_stale_terminal_action_in_all_lifecycle_orders(order: str):
    """Recovery before activation (pending), after activation (active), or in-flight retires terminal-era actions."""
    gameplay, defeat = structured_scene(31), structured_scene(81)
    ref = build_terminal_screen(encode_jpeg(defeat), source_attempt=196)
    assert ref is not None

    writer, edges, tick = scheduler_fixture()
    ep = Episode((512, 288), None, (), frozenset(), ['w', 'enter'], terminal_screens=(ref,))
    writer.short = ep.short
    engine = NS(condition=Condition(), cancel=Event())

    stale_plan = Drive(
        view='pan', keys=[], review_ms=2000,
        chunk=dict(steps=[dict(control='enter', at_ms=200, duration_ms=60)]),
    )
    in_flight_ev = None
    if order == 'pending':
        writer.pending, writer.pending_source = (29, stale_plan), (15, False)
    elif order == 'active':
        writer.pending, writer.pending_source = (29, stale_plan), (15, False)
        tick(1.18, generation=29)
        assert writer.generation == 29
    else:
        in_flight_ev = writer.visual.begin_review(15)

    exited, _ = _commit_exit(ep, writer, engine, gameplay=gameplay, defeat=defeat, gen=29)
    assert exited.onset_frame == 20 and exited.frame == 22

    for t in (1.34, 1.40, 1.50, 1.65, 1.80):
        tick(t, generation=29)

    assert ('enter', True) not in edges
    assert writer.visual.urgent is True
    assert writer.applied_seq >= exited.onset_frame
    assert writer.visual.expired(15, measuring=False, tracking=False) == 'terminal_view_exited'
    assert writer.visual.history[-1]['kind'] == 'terminal_view_exited'
    assert writer.visual.history[-1]['effect'] == 'reobserve_fresh_frame'
    if order == 'in_flight':
        assert in_flight_ev is not None and in_flight_ev.is_set()
        assert writer.visual.superseded_by == 'terminal_view_exited'


@pytest.mark.parametrize('source_frame,expect_preserved', [(19, False), (20, True), (22, True), (25, True)])
def test_recovery_cutoff_boundary_and_independent_post_recovery_action(source_frame: int, expect_preserved: bool):
    """Exact cutoff boundary at onset_frame (20): F19 retires, F20/F22/F25 survive and execute normally."""
    gameplay, defeat = structured_scene(33), structured_scene(83)
    ref = build_terminal_screen(encode_jpeg(defeat), source_attempt=196)
    assert ref is not None

    writer, edges, tick = scheduler_fixture()
    ep = Episode((512, 288), None, (), frozenset(), ['w', 'd'], terminal_screens=(ref,))
    writer.short = ep.short
    engine = NS(condition=Condition(), cancel=Event())

    writer.pending = (30, Drive(view='pan', keys=['w'], travel=True, review_ms=1400))
    writer.pending_source = (source_frame, False)

    exited, _ = _commit_exit(ep, writer, engine, gameplay=gameplay, defeat=defeat, gen=30)
    assert exited.onset_frame == 20 and exited.frame == 22

    for t in (1.35, 1.42, 1.50):
        tick(t, generation=30)

    assert (('w', True) in edges) is expect_preserved
    if expect_preserved:
        assert writer.visual.expired(source_frame, measuring=False, tracking=False) is None
        assert writer.awaiting_feedback_frame(1.50)
        assert writer.visual.urgent is False
    else:
        assert writer.visual.expired(source_frame, measuring=False, tracking=False) == 'terminal_view_exited'
        assert writer.visual.urgent is True


def test_direct_scheduler_recovery_boundary_preserves_same_frame_and_human_epoch():
    """Direct retire_stale_actions_for_terminal_view(kind='terminal_view_exited') respects signal.seq and control_epoch."""
    for source_frame, expect_retired in ((99, True), (100, False)):
        writer, edges, tick = scheduler_fixture()
        original_epoch = writer.control_epoch
        writer.pending = (2, Drive(view='pan', keys=['w'], review_ms=1000))
        writer.pending_source = (source_frame, False)
        tick(1.0, generation=2)
        edges.clear()

        retired = writer.retire_stale_actions_for_terminal_view(
            _sig(100, 1.05, 2), kind='terminal_view_exited',
        )
        assert writer.control_epoch is original_epoch and not writer.control_epoch.is_set()
        assert bool(retired) is expect_retired
        assert (writer.visual.expired(source_frame, measuring=False, tracking=False) == 'terminal_view_exited') is expect_retired


def test_recovery_retires_stale_tactical_watch_and_preserves_fresh_review():
    """Recovery clears stale pre-recovery TacticalActor watch/proposal while sparing fresh reviews."""
    gameplay, defeat = structured_scene(34), structured_scene(84)
    ref = build_terminal_screen(encode_jpeg(defeat), source_attempt=196)
    assert ref is not None

    writer, _, _ = scheduler_fixture()
    ep = Episode((512, 288), None, (), frozenset(), ['w', 'd'], terminal_screens=(ref,))
    writer.short = ep.short
    tactics = TacticalActor(None, 'offline', NS(fast_note=None), NS(context=lambda allowed: [], tag='keep'))
    tactics.armed_epoch = writer.control_epoch
    tactics.watch = Watch('d', Rectangle(left=100, top=100, right=400, bottom=240), 14, 14)
    prop_event = dict(frame=14, status='pending')
    tactics.proposal = NS(event=prop_event)
    tactics.events.append(prop_event)
    ep.tactics = tactics
    engine = NS(condition=Condition(), cancel=Event())

    fresh_review = writer.visual.begin_review(20)
    _commit_exit(ep, writer, engine, gameplay=gameplay, defeat=defeat, gen=1)

    assert tactics.watch is None and tactics.proposal is None
    assert prop_event['status'] == 'expired_encounter'
    assert prop_event['expiry']['reason'] == 'terminal_view_exited'
    assert not fresh_review.is_set() and writer.visual.review_frame == 20


def test_startup_directly_on_terminal_screen_latches_silently_then_retires_on_recovery():
    """Starting directly on a terminal screen does not fire on entry, then retires opening terminal plan on recovery."""
    gameplay, defeat = structured_scene(35), structured_scene(85)
    black = np.zeros_like(defeat)
    ref = build_terminal_screen(encode_jpeg(defeat), source_attempt=196)
    assert ref is not None

    writer, edges, tick = scheduler_fixture()
    ep = Episode((512, 288), None, (), frozenset(), ['enter', 'w'], terminal_screens=(ref,))
    writer.short = ep.short
    engine = NS(condition=Condition(), cancel=Event())

    assert ep.terminal_screens.observe(1, 100, 0, black) is None
    assert ep.terminal_screens.observe(2, 160, 0, defeat) is None
    assert ep.terminal_screens.observe(3, 220, 0, defeat) is None
    assert ep.terminal_screens.observe(4, 280, 0, defeat) is None
    assert ep.terminal_screens.is_active is True

    writer.pending = (1, Drive(view='pan', keys=[], chunk=dict(steps=[dict(control='enter', at_ms=150, duration_ms=50)])))
    writer.pending_source = (6, False)

    assert ep.terminal_screens.observe(10, 400, 0, gameplay) is None
    assert ep.terminal_screens.observe(11, 460, 0, gameplay) is None
    exited = ep.terminal_screens.observe(12, 520, 0, gameplay)
    assert exited is not None and exited.transition == 'exited' and exited.onset_frame == 10
    assert ep.terminal_screens.is_active is False

    with engine.condition:
        ep.commit_terminal_match_locked(exited, _sig(12, 0.52, 1), writer, engine, reset_clock=False)
    for t in (0.55, 0.65, 0.75, 0.90):
        tick(t, generation=1)
    assert ('enter', True) not in edges
    assert writer.visual.expired(6, measuring=False, tracking=False) == 'terminal_view_exited'


def test_multiple_consecutive_terminal_transitions_and_expiry_precedence():
    """Repeated enter -> exit -> enter -> exit transitions emit once each and keep expiry reasons accurate."""
    gameplay_a, gameplay_b, defeat = structured_scene(36), structured_scene(37), structured_scene(86)
    ref = build_terminal_screen(encode_jpeg(defeat), source_attempt=196)
    assert ref is not None

    writer, _, _ = scheduler_fixture()
    ep = Episode((512, 288), None, (), frozenset(), ['w'], terminal_screens=(ref,))
    engine = NS(condition=Condition(), cancel=Event())
    seq_plan = [
        (1, 100, gameplay_a),
        (2, 160, defeat), (3, 220, defeat), (4, 280, defeat), (5, 340, defeat),
        (6, 400, gameplay_a), (7, 460, gameplay_a), (8, 520, gameplay_a), (9, 580, gameplay_b),
        (10, 640, defeat), (11, 700, defeat), (12, 760, defeat),
        (13, 820, gameplay_b), (14, 880, gameplay_b), (15, 940, gameplay_b),
    ]
    transitions = []
    for frame, ms, img in seq_plan:
        ev = ep.terminal_screens.observe(frame, ms, 0, img)
        if ev is not None:
            transitions.append((ev.frame, ev.onset_frame, ev.transition))
            with engine.condition:
                ep.commit_terminal_match_locked(ev, _sig(ev.frame, ev.ms / 1000.0, 1), writer, engine)
            if ev.frame == 12:
                assert writer.visual.expired(9, measuring=False, tracking=False) == 'prior_terminal_view'
                assert writer.visual.expired(5, measuring=False, tracking=False) == 'prior_terminal_view'

    assert transitions == [(4, 2, 'entered'), (8, 6, 'exited'), (12, 10, 'entered'), (15, 13, 'exited')]
    assert writer.visual.expired(12, measuring=False, tracking=False) == 'terminal_view_exited'
    assert writer.visual.expired(13, measuring=False, tracking=False) is None


def test_invalid_blank_localized_frames_gaps_and_brief_flickers_do_not_emit_exit():
    """Black/uniform/localized screens, >180ms gaps, segment breaks, and brief flickers never fabricate recovery."""
    gameplay, defeat = structured_scene(38), structured_scene(88)
    black, uniform = np.zeros_like(defeat), np.full_like(defeat, 40)
    corner = np.zeros_like(defeat)
    corner[:64, :64] = defeat[:64, :64]

    ref = build_terminal_screen(encode_jpeg(defeat), source_attempt=196)
    assert ref is not None
    w = TerminalScreenWatcher((ref,))

    assert w.observe(1, 100, 0, gameplay) is None
    assert w.observe(2, 160, 0, defeat) is None
    assert w.observe(3, 220, 0, defeat) is None
    assert w.observe(4, 280, 0, defeat).transition == 'entered'

    for idx, img in enumerate((black, uniform, corner, black, uniform, corner), start=5):
        assert w.observe(idx, 280 + (idx - 4) * 60, 0, img) is None
    assert w.is_active is True

    assert w.observe(11, 700, 0, gameplay) is None
    assert w.observe(12, 760, 0, gameplay) is None
    assert w.observe(13, 820, 0, defeat) is None
    assert w.is_active is True

    assert w.observe(14, 880, 0, gameplay) is None
    assert w.observe(15, 940, 0, gameplay) is None
    assert w.observe(16, 1180, 0, gameplay) is None  # 240ms gap resets streak
    assert w.observe(17, 1240, 0, gameplay) is None
    assert w.is_active is True

    assert w.observe(18, 1300, 1, gameplay) is None  # segment break resets streak
    assert w.observe(19, 1360, 1, gameplay) is None
    assert w.is_active is True

    ev = w.observe(20, 1420, 1, gameplay)
    assert ev is not None and ev.transition == 'exited' and ev.onset_frame == 18
    assert w.is_active is False


def test_live_plan_dedicated_watcher_retires_stale_terminal_decision_and_runs_post_recovery_plan():
    """End-to-end LivePlan + observe_terminal_screens cancels stale terminal-era review on recovery."""
    gameplay, defeat = structured_scene(39), structured_scene(89)
    ref = build_terminal_screen(encode_jpeg(defeat), source_attempt=196)
    assert ref is not None

    ep = Episode((512, 288), None, (), frozenset(), ['w', 'enter'], terminal_screens=(ref,))
    writer, edges, _ = scheduler_fixture()
    writer.scope = NS(max_ms=None, area=Box(x=0, y=0, width=512, height=288), controls=['w', 'enter'])
    writer.short = ep.short
    origin = perf_counter()
    writer.clock, writer.origin = perf_counter, origin
    detector = NS(
        generation=0, viewport=lambda p: p, prompt_viewport=lambda p: p,
        panorama=NS(estimate=None), prepare=lambda frame, drive, catalog=None: drive,
        record_motion=lambda *a, **kw: None,
    )
    detector.publish = lambda gen, patch: setattr(detector, 'generation', gen)
    writer.detector = detector
    view = NS(scope=writer.scope, live_image=lambda frame: (f'f{frame.seq}', 'image/jpeg', 'AAAA'))
    engine = NS(
        condition=Condition(), cancel=Event(), latest_frame=None, signal=None,
        scheduler=writer, origin=origin, awaiting_foreground=False, foreground_waits=0,
    )

    entered_review, release_review, fresh_published = Event(), Event(), Event()
    seen_frames: list[int] = []

    class _Client:
        def decide_live(self, *, prompt_text, images, controls, cancel, **kw):
            with engine.condition:
                seq = engine.scheduler.visual.review_frame
            seen_frames.append(seq)
            if len(seen_frames) == 1:
                entered_review.set()
                while not cancel.is_set() and not release_review.is_set():
                    release_review.wait(0.01)
                if cancel.is_set():
                    raise CancellationRequested('superseded')
                return Decision(kind='drive', summary='stale enter', drive=Drive(view='pan', keys=['enter'], review_ms=1000))
            if len(seen_frames) == 2:
                fresh_published.set()
                return Decision(kind='drive', summary='fresh travel', drive=Drive(view='pan', keys=['w'], review_ms=1000))
            while not cancel.is_set() and not release_review.is_set():
                release_review.wait(0.01)
            raise CancellationRequested('done')

    plan = LivePlan(view, _Client(), 'test recovery', [], budget=4, trace=[], hud=None)

    def _run_review():
        try: plan._review(engine, detector)
        except CancellationRequested:
            if not engine.cancel.is_set(): raise

    watch_worker = Thread(target=ep.observe_terminal_screens, args=(engine, detector), kwargs=dict(interval_sec=0.03), daemon=True)
    plan_worker = Thread(target=_run_review, daemon=True)
    watch_worker.start()

    def push(seq: int, offset: float, img: np.ndarray, *, wait_sampled: int | None = None, tick: bool = False):
        ts = origin + offset
        sig = _sig(seq, ts, detector.generation)
        with engine.condition:
            writer.clock = lambda t=ts: t
            engine.latest_frame, engine.signal = Frame(seq=seq, captured=ts, arrived=ts, pixels=img), sig
            if tick:
                writer.tick(sig, 1, Tuning(), lambda: False)
            engine.condition.notify_all()
        if wait_sampled is not None:
            deadline = perf_counter() + 2.0
            while perf_counter() < deadline:
                if ep.terminal_watch_stats.sampled >= wait_sampled:
                    return
                Event().wait(0.005)
            raise AssertionError(f'terminal watcher stalled before {wait_sampled} samples')

    try:
        for seq, off, img, ws in ((1, .10, gameplay, 1), (2, .16, defeat, 2), (3, .22, defeat, 3), (4, .28, defeat, 4)):
            push(seq, off, img, wait_sampled=ws)
        assert ep.terminal_screens.is_active is True
        push(5, .34, defeat, wait_sampled=5)
        plan_worker.start()
        assert entered_review.wait(2.0)
        for seq, off, img, ws in ((6, .40, gameplay, 6), (7, .46, gameplay, 7), (8, .52, gameplay, 8)):
            push(seq, off, img, wait_sampled=ws)
        assert ep.terminal_screens.is_active is False

        push(9, 0.58, gameplay, wait_sampled=9)
        assert fresh_published.wait(2.0)
        deadline = perf_counter() + 2.0
        while perf_counter() < deadline and detector.generation < 1:
            Event().wait(0.005)
        assert detector.generation >= 1

        push(10, 0.64, gameplay, tick=True)
        assert seen_frames[0] == 5 and seen_frames[1] >= 8
        assert any('superseded by terminal_view_exited' in line for line in plan.trace)
        assert ('enter', True) not in edges and ('w', True) in edges
    finally:
        release_review.set()
        engine.cancel.set()
        with engine.condition:
            engine.condition.notify_all()
        watch_worker.join(2.0)
        plan_worker.join(2.0)
        assert not watch_worker.is_alive() and not plan_worker.is_alive()
