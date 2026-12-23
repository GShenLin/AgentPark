"""Portable positive & negative regression tests for decoupled low-latency terminal-screen watching."""
from __future__ import annotations

from threading import Condition, Event, Thread
from time import perf_counter
from types import SimpleNamespace as NS

import numpy as np
import pytest

from src.computer_use.fast_actor.learning.recording import Episode
from src.computer_use.fast_actor.terminal_screen import build_terminal_screen
from src.computer_use.realtime.action_space import ActionChunk, ChunkAction
from src.computer_use.realtime.capture import Frame
from src.computer_use.realtime.drive import Drive, DriveMatch
from src.computer_use.realtime.move_clock import Forecast, GuardPlan, Move, Prefix
from src.computer_use.realtime.policy import Box, Signal, Tuning
from tests.test_computer_use_live_cadence import scheduler_fixture
from tests.test_computer_use_terminal_screen_watcher import encode_jpeg, structured_scene


def _sig(seq: int, ts: float, gen: int = 1) -> Signal:
    return Signal(
        revision=1, seq=seq, captured=ts, arrived=ts, since=ts - 1.0, streak=2,
        match=DriveMatch(score=1.0, x=0, y=0, scale=1.0, anchor_score=1.0, generation=gen, offset=None),
        controls=(),
    )


def _watch_env(defeat_img: np.ndarray):
    ref = build_terminal_screen(encode_jpeg(defeat_img), source_attempt=191)
    assert ref is not None
    ep = Episode((512, 288), None, (), frozenset(), ['w', 'r', 'mouse_right'], terminal_screens=(ref,))
    writer, edges, _ = scheduler_fixture()
    writer.scope = NS(max_ms=None, area=Box(x=0, y=0, width=512, height=288), controls=['w', 'r', 'mouse_right'])
    writer.short = ep.short
    origin = perf_counter() - 1.0
    writer.origin = origin
    writer.clock = lambda: origin + 1.0
    engine = NS(
        condition=Condition(), cancel=Event(), awaiting_foreground=False, foreground_waits=0,
        latest_frame=None, signal=None, scheduler=writer, origin=origin,
    )
    detector = NS(
        generation=0, panorama=NS(estimate=None),
        viewport=lambda p: p, prompt_viewport=lambda p: p,
        publish=lambda gen, patch: setattr(detector, 'generation', gen),
        record_motion=lambda *a, **kw: None,
    )
    writer.detector = detector
    return ep, writer, edges, engine, detector, origin


def _wait_sampled(ep: Episode, target: int, timeout: float = 2.0) -> None:
    deadline = perf_counter() + timeout
    while ep.terminal_watch_stats.sampled < target and perf_counter() < deadline:
        Event().wait(0.005)
    assert ep.terminal_watch_stats.sampled >= target, (ep.terminal_watch_stats.sampled, target)


def test_dedicated_terminal_watch_confirms_during_slow_episode_sample_and_cancels_stale_pending_chunk():
    """Heavy Episode.sample() stall (>300ms) cannot starve terminal confirmation or leak stale pending actions."""
    gameplay = structured_scene(21)
    defeat = structured_scene(82)
    ep, writer, edges, engine, detector, origin = _watch_env(defeat)

    # Gate Episode.sample() on frame 101 to simulate heavy perception stalling like R193 (>180ms gaps).
    sample_entered, release_sample = Event(), Event()
    orig_sample = ep.sample
    stale_move = Move(
        number=7, name='old',
        prefixes=[Prefix(source='fixture', width=4, height=4, lead_ms=200, threshold=0.9, verified=True, features='0' * 128)],
        recent_outcomes=[True], residuals=[0],
    )
    ep.clock.moves[7] = stale_move
    ep.clock.observe = lambda seq, ms, *a, **kw: (
        Forecast(7, seq, ms, ms + 200, 0.95, 1.0, True) if seq == 101 else None
    )
    ep.short.publish(1, None, guard=GuardPlan(control='mouse_right', hold_ms=100, earliest_ms=200, latest_ms=40))

    def slow_sample(seq, ms, frame, policy, **kw):
        if seq == 101:
            sample_entered.set()
            assert release_sample.wait(3.0)
        return orig_sample(seq, ms, frame, policy, **kw)

    ep.sample = slow_sample

    lock_held: list[bool] = []
    seen_seqs: list[int] = []
    orig_inspect = ep.terminal_screens.inspect_frame
    orig_advance = ep.terminal_screens.advance

    def checked_inspect(bgr, *, preferred_ref_idx=None):
        lock_held.append(bool(engine.condition._is_owned()))
        return orig_inspect(bgr, preferred_ref_idx=preferred_ref_idx)

    def checked_advance(frame, ms, segment, **kw):
        seen_seqs.append(frame)
        return orig_advance(frame, ms, segment, **kw)

    ep.terminal_screens.inspect_frame = checked_inspect
    ep.terminal_screens.advance = checked_advance

    ep._terminal_watcher_dedicated = True
    ep_worker = Thread(target=ep.observe, args=(engine, detector), daemon=True)
    watch_worker = Thread(target=ep.observe_terminal_screens, args=(engine, detector), kwargs=dict(interval_sec=0.035), daemon=True)
    ep_worker.start()
    watch_worker.start()
    try:
        def push(seq: int, t_offset: float, img: np.ndarray, *, tick_writer: bool = False):
            ts = origin + t_offset
            sig = _sig(seq, ts, max(1, detector.generation))
            with engine.condition:
                writer.clock = lambda t=ts: t
                engine.latest_frame = Frame(seq=seq, captured=ts, arrived=ts, pixels=img)
                engine.signal = sig
                if tick_writer:
                    writer.tick(sig, 1, Tuning(), lambda: False)
                engine.condition.notify_all()

        # Frame 100 gameplay prelude -> sampled by both threads.
        push(100, 1.00, gameplay)
        _wait_sampled(ep, 1)

        # Frame 101 stalls Episode.sample() while a stale policy (source F100) with chunk r+mouse_right waits pending.
        writer.pending = (2, Drive(
            view='pan', keys=[],
            chunk=ActionChunk(steps=[
                ChunkAction(control='r', duration_ms=60),
                ChunkAction(control='mouse_right', at_ms=120, duration_ms=60),
            ]),
        ))
        writer.pending_source = (100, True)
        detector.generation = 2
        push(101, 1.05, gameplay)
        assert sample_entered.wait(2.0)
        _wait_sampled(ep, 2)

        # While Episode.sample() is STILL blocked on F101, defeat screen arrives continuously at 55ms cadence.
        push(110, 1.11, defeat)
        _wait_sampled(ep, 3)
        push(113, 1.165, defeat)
        _wait_sampled(ep, 4)
        push(116, 1.22, defeat)
        _wait_sampled(ep, 5)

        deadline = perf_counter() + 2.0
        while len(ep.terminal_matches) < 1 and perf_counter() < deadline:
            Event().wait(0.005)
        assert len(ep.terminal_matches) == 1
        assert ep.terminal_matches[0]['frame'] == 116
        assert writer.visual.last_terminal_view == 116
        # Stale pending policy (source 100 < 116) was already retired before activation!
        push(118, 1.27, defeat, tick_writer=True)
        push(120, 1.35, defeat, tick_writer=True)
        assert ('r', True) not in edges and ('mouse_right', True) not in edges

        # Now release slow Episode.sample(101): stale F101 forecast must NOT be offered after F116 terminal view!
        release_sample.set()
        deadline = perf_counter() + 2.0
        while (ep.latest is None or ep.latest.sample.frame < 101) and perf_counter() < deadline:
            Event().wait(0.005)
        assert ep.short.appointment is None and not ep.forecasts

        assert lock_held and all(held is False for held in lock_held)
        assert len(seen_seqs) == len(set(seen_seqs))  # Never re-sample same frame or duplicate across threads.
        tw = ep.stats()['terminal_watch']
        assert tw['sampled'] >= 5 and tw['discontinuities'] == 0 and tw['stale_epoch'] == 0
    finally:
        release_sample.set()
        engine.cancel.set()
        with engine.condition:
            engine.condition.notify_all()
        watch_worker.join(2.0)
        ep_worker.join(2.0)
        ep._terminal_watcher_dedicated = False
        assert not watch_worker.is_alive() and not ep_worker.is_alive()


@pytest.mark.parametrize('hole_kind', ['capture_gap', 'focus_loss', 'epoch_change', 'dip_frame'])
def test_dedicated_terminal_watch_never_fabricates_continuity_across_real_holes_or_dips(hole_kind: str):
    """Real >180ms capture holes, focus loss, epoch resets, and brief dips break candidate streaks cleanly."""
    gameplay = structured_scene(31)
    defeat = structured_scene(94)
    ep, writer, _, engine, detector, origin = _watch_env(defeat)
    watch_worker = Thread(target=ep.observe_terminal_screens, args=(engine, detector), kwargs=dict(interval_sec=0.035), daemon=True)
    watch_worker.start()
    try:
        def push(seq: int, t_offset: float, img: np.ndarray):
            ts = origin + t_offset
            sig = _sig(seq, ts, 1)
            with engine.condition:
                engine.latest_frame = Frame(seq=seq, captured=ts, arrived=ts, pixels=img)
                engine.signal = sig
                engine.condition.notify_all()

        push(1, 1.00, gameplay)
        _wait_sampled(ep, 1)
        # First 2 defeat frames (only 60ms < 100ms, 2 < 3 frames).
        push(2, 1.05, defeat)
        _wait_sampled(ep, 2)
        push(3, 1.11, defeat)
        _wait_sampled(ep, 3)
        assert not ep.terminal_matches

        if hole_kind == 'capture_gap':
            # Real 240ms missing-frame gap (> 180ms): next single frame MUST NOT confirm across the hole!
            push(4, 1.35, defeat)
            _wait_sampled(ep, 4)
            assert not ep.terminal_matches
            push(5, 1.40, defeat)
            _wait_sampled(ep, 5)
            assert not ep.terminal_matches
            push(6, 1.46, defeat)
            _wait_sampled(ep, 6)
            assert len(ep.terminal_matches) == 1 and ep.terminal_matches[0]['onset_frame'] == 4
            assert ep.terminal_watch_stats.discontinuities >= 1
        elif hole_kind == 'focus_loss':
            with engine.condition:
                engine.awaiting_foreground = True
                engine.foreground_waits += 1
                engine.condition.notify_all()
            Event().wait(0.03)
            with engine.condition:
                engine.awaiting_foreground = False
                engine.condition.notify_all()
            push(4, 1.17, defeat)
            _wait_sampled(ep, 4)
            assert not ep.terminal_matches  # Did not bridge across focus loss!
            assert ep.terminal_watch_stats.discontinuities == 1
        elif hole_kind == 'epoch_change':
            with engine.condition:
                writer.control_epoch.set()
                writer.control_epoch = Event()
                engine.condition.notify_all()
            push(4, 1.17, defeat)
            _wait_sampled(ep, 4)
            assert not ep.terminal_matches  # Did not bridge across epoch change!
            assert ep.terminal_watch_stats.discontinuities == 1
        else:
            # Brief non-matching dip frame resets streak; 2 following frames (<100ms) cannot confirm.
            push(4, 1.16, gameplay)
            _wait_sampled(ep, 4)
            push(5, 1.21, defeat)
            _wait_sampled(ep, 5)
            push(6, 1.26, defeat)
            _wait_sampled(ep, 6)
            assert not ep.terminal_matches
    finally:
        engine.cancel.set()
        with engine.condition:
            engine.condition.notify_all()
        watch_worker.join(2.0)
        assert not watch_worker.is_alive()


def test_dedicated_terminal_watch_unlatches_after_revival_and_preserves_fresh_policy_and_noop_without_refs():
    """Mid-round defeat confirms, black frames stay latched, revival unlatches, fresh post-revival 'w' fires."""
    gameplay = structured_scene(45)
    defeat = structured_scene(96)
    black = np.zeros_like(defeat)
    ep, writer, edges, engine, detector, origin = _watch_env(defeat)
    watch_worker = Thread(target=ep.observe_terminal_screens, args=(engine, detector), kwargs=dict(interval_sec=0.035), daemon=True)
    watch_worker.start()
    try:
        def push(seq: int, t_offset: float, img: np.ndarray, *, tick_writer: bool = False):
            ts = origin + t_offset
            sig = _sig(seq, ts, max(1, detector.generation))
            with engine.condition:
                writer.clock = lambda t=ts: t
                engine.latest_frame = Frame(seq=seq, captured=ts, arrived=ts, pixels=img)
                engine.signal = sig
                if tick_writer:
                    writer.tick(sig, 1, Tuning(), lambda: False)
                engine.condition.notify_all()

        push(10, 1.00, gameplay)
        _wait_sampled(ep, 1)
        for idx, (seq, t_off) in enumerate(((11, 1.05), (12, 1.11), (13, 1.16)), 2):
            push(seq, t_off, defeat)
            _wait_sampled(ep, idx)
        assert len(ep.terminal_matches) == 1 and ep.terminal_screens.is_active is True

        # Black frames must keep watcher latched.
        for idx, (seq, t_off) in enumerate(((14, 1.21), (15, 1.27), (16, 1.32)), 5):
            push(seq, t_off, black)
            _wait_sampled(ep, idx)
        assert ep.terminal_screens.is_active is True

        # Genuine revival gameplay unlatches watcher cleanly.
        for idx, (seq, t_off) in enumerate(((17, 1.38), (18, 1.44), (19, 1.50)), 8):
            push(seq, t_off, gameplay)
            _wait_sampled(ep, idx)
        assert ep.terminal_screens.is_active is False

        # Fresh post-revival policy (source F18 > last_terminal_view F13) runs 'w' untouched!
        writer.pending = (2, Drive(view='pan', keys=['w'], review_ms=1000))
        writer.pending_source = (18, False)
        detector.generation = 2
        push(20, 1.56, gameplay, tick_writer=True)
        assert ('w', True) in edges and writer.generation == 2 and writer.awaiting_feedback_frame(origin + 1.60)
    finally:
        engine.cancel.set()
        with engine.condition:
            engine.condition.notify_all()
        watch_worker.join(2.0)
        assert not watch_worker.is_alive()

    # Without verified references, observe_terminal_screens returns immediately with zero work.
    empty_ep = Episode((512, 288), None, (), frozenset(), ['w'], terminal_screens=())
    empty_ep.observe_terminal_screens(engine, detector)
    assert empty_ep.terminal_watch_stats.sampled == 0 and 'terminal_watch' not in empty_ep.stats()
