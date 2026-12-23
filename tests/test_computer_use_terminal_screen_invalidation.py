"""Unit and scheduler-boundary tests for selective terminal-screen invalidation and reaction retirement."""
from __future__ import annotations

from threading import Event, Thread
from time import perf_counter
from types import SimpleNamespace as NS

import numpy as np
import pytest

from src.computer_use.fast_actor.learning.tactics import TacticalActor
from src.computer_use.fast_actor.live import Decision
from src.computer_use.fast_actor.live_session import LivePlan
from src.computer_use.realtime.action_space import ActionChunk, ChunkAction
from src.computer_use.realtime.capture import Frame
from src.computer_use.realtime.drive import Drive, DriveMatch
from src.computer_use.realtime.key_prompt import KeyHit, Watch
from src.computer_use.realtime.policy import Box, Signal, Tuning
from src.computer_use.realtime.short_horizon import ShortHorizon
from src.computer_use.realtime.visual_pattern import Rectangle
from src.runtime_cancellation import CancellationRequested
from tests.test_computer_use_combat_observation_live import _live_harness
from tests.test_computer_use_gauge_attempts import game as gauge_attempts_game
from tests.test_computer_use_live_cadence import scheduler_fixture


def _sig(seq: int, ts: float, gen: int = 0, *, stuck: bool = False) -> Signal:
    return Signal(
        revision=1, seq=seq, captured=ts, arrived=ts, since=1.0, streak=2,
        match=DriveMatch(score=1.0, x=0, y=0, scale=1.0, anchor_score=1.0, generation=gen, offset=None, stuck=stuck),
        controls=(),
    )


@pytest.mark.parametrize(('src_frame', 'expect_cancelled'), [
    (23278, True),   # One frame earlier than confirmation -> must cancel.
    (23279, False),  # Same frame as confirmation -> must preserve.
    (23282, False),  # Later frame than confirmation -> must preserve.
])
def test_delayed_confirmation_selectively_cancels_only_older_in_flight_reviews(src_frame, expect_cancelled):
    """Real LivePlan._review + ObservationHistory.next_frame with no active policy: only src < confirm cancels."""
    writer, _, engine, detector, view, _ = _live_harness(['d', 'w'], lambda *_: None)
    seen: list[bool] = []
    ts = perf_counter()

    def decide_live(*, cancel, images, **kw):
        with engine.condition:
            writer.retire_stale_actions_for_terminal_view(_sig(23279, ts - 0.05, 0))
            seen.append(cancel.is_set())
        return Decision(kind='blocked', summary='review returned')

    plan = LivePlan(view, NS(decide_live=decide_live), 'offline', [], budget=1, trace=[], hud=None)
    engine.latest_frame = Frame(seq=src_frame, captured=ts, arrived=ts, pixels=np.zeros((32, 32, 3), dtype=np.uint8))
    engine.signal = _sig(src_frame, ts, 0)
    plan._review(engine, detector)

    assert seen == [expect_cancelled]
    assert writer.reviews_discarded == int(expect_cancelled)
    assert writer.visual.expired(src_frame, measuring=False, tracking=False) == (
        'prior_terminal_view' if expect_cancelled else None
    )


def test_stale_active_fresh_review_and_delayed_confirm_during_fresh_wait_stay_independent():
    """Old active/pending, fresh in-flight review, and fresh active review_ms/stillness waits stay independent."""
    # 1) Stale active (gen1, source=100) + FRESH in-flight review (frame=200) + delayed confirm (150):
    #    retires gen1 without cancelling review 200 or setting urgent=True.
    writer, edges, engine, detector, view, push_live = _live_harness(['w', 'e'], lambda *_: None)
    seen_cancel: list[bool] = []
    calls = 0
    review2_done = Event()

    def decide_live(*, cancel, **kw):
        nonlocal calls
        calls += 1
        if calls == 1:
            return Decision(kind='drive', summary='stale gen1 movement',
                            drive=Drive(view='pan', keys=['w'], review_ms=10))
        with engine.condition:
            retired = writer.retire_stale_actions_for_terminal_view(_sig(150, perf_counter() - 0.02, 1))
            assert retired == (1,)
            seen_cancel.append(cancel.is_set())
        review2_done.set()
        return Decision(kind='drive', summary='fresh post-terminal action',
                        drive=Drive(view='pan', keys=['e'], review_ms=1500))

    plan = LivePlan(view, NS(decide_live=decide_live), 'offline', [], budget=3, trace=[], hud=None)

    def run_review():
        try:
            plan._review(engine, detector)
        except CancellationRequested:
            if not engine.cancel.is_set():
                raise

    worker = Thread(target=run_review, daemon=True)
    worker.start()
    try:
        # Publish and activate stale gen1 from frame 100.
        push_live(100, perf_counter())
        deadline = perf_counter() + 2.0
        while writer.generation < 1 and perf_counter() < deadline:
            push_live(101, perf_counter())
            Event().wait(0.01)
        assert writer.generation == 1 and writer.down == {'w'}
        # Wait past gen1's 10ms review_ms, then feed fresh frame 200 >= 150 for review #2.
        Event().wait(0.025)
        push_live(200, perf_counter())
        assert review2_done.wait(timeout=2.0)
        seq = 201
        deadline = perf_counter() + 2.0
        while writer.generation < 2 and perf_counter() < deadline:
            push_live(seq, perf_counter())
            seq += 1
            Event().wait(0.01)
        assert seen_cancel == [False]
        assert writer.reviews_discarded == 0
        assert writer.generation == 2 and writer.down == {'e'}
        assert writer.visual.urgent is False
        # Fresh gen2's 1500ms review_ms wait MUST remain intact!
        assert writer.awaiting_feedback_frame(perf_counter() + 0.05) is True
    finally:
        engine.cancel.set()
        with engine.condition:
            engine.condition.notify_all()
        worker.join(timeout=2.0)
        assert not worker.is_alive()

    # 2) Delayed confirm (150) arriving while FRESH active policy (gen2, source=200) is waiting on stillness_wait
    #    or review_ms MUST NOT clear its wait or wake next_frame early.
    writer2, _, _ = scheduler_fixture()
    writer2.scope = NS(max_ms=None, area=Box(x=0, y=0, width=64, height=64), controls=['w', 'd', 'e'])
    writer2.origin = 1.0
    writer2.pending = (2, Drive(
        view='pan', keys=['w'], travel=True,
        on_stillness=ActionChunk(steps=[ChunkAction(control='d', duration_ms=400)]),
    ))
    writer2.pending_source = (200, False)
    writer2.clock = lambda: 1.00
    writer2.tick(_sig(201, 1.00, 2), 1, Tuning(), lambda: False)
    writer2.clock = lambda: 1.60
    writer2.tick(_sig(220, 1.60, 2, stuck=True), 1, Tuning(), lambda: False)
    assert writer2.down == {'d'} and writer2.awaiting_feedback_frame(1.70) is True
    in_flight = writer2.visual.review
    assert writer2.retire_stale_actions_for_terminal_view(_sig(150, 1.50, 2)) == ()
    assert not in_flight.is_set() and writer2.visual.urgent is False
    assert writer2._stillness_wake_at is not None and writer2.awaiting_feedback_frame(1.70) is True
    assert writer2.down == {'d'}

    # 3) Stale active (gen1, source=100) + FRESH pending (gen2, source=200) + delayed confirm (150):
    #    retires gen1 while preserving fresh pending gen2 untouched!
    writer3, _, _ = scheduler_fixture()
    writer3.scope = NS(max_ms=None, area=Box(x=0, y=0, width=64, height=64), controls=['w', 'e'])
    writer3.origin = 1.0
    writer3.pending = (1, Drive(view='pan', keys=['w']))
    writer3.pending_source = (100, False)
    writer3.clock = lambda: 1.00
    writer3.tick(_sig(101, 1.00, 1), 1, Tuning(), lambda: False)
    writer3.pending = (2, Drive(view='pan', keys=['e'], review_ms=1200))
    writer3.pending_source = (200, False)
    assert writer3.retire_stale_actions_for_terminal_view(_sig(150, 1.50, 1)) == (1,)
    assert writer3.visual.urgent is False
    writer3.clock = lambda: 1.60
    writer3.tick(_sig(201, 1.60, 2), 1, Tuning(), lambda: False)
    assert writer3.generation == 2 and writer3.down == {'e'}
    assert writer3.awaiting_feedback_frame(1.70) is True


def test_retire_stale_gauge_no_depletion_and_tactical_unmeasured_watch_without_harming_normal_paths():
    """Terminal retirement clears armed no_depletion and unmeasured TacticalActor.watch without breaking gauge_loss."""
    # 1) Reproduce gauge_attempts: at(1.24) retire gen1 -> at(1.32) must NOT fire no_depletion pressing 'w'.
    writer, edges, at = gauge_attempts_game()
    at(1.24)
    before = len(edges)
    retired = writer.retire_stale_actions_for_terminal_view(_sig(1240, 1.24, 1))
    at(1.32)
    assert retired == (1,)
    assert edges[before:] == [('mouse_left', False)]
    assert writer.stats()['no_depletion_events'] == []

    # 2) Unmeasured TacticalActor.watch (source_frame=900, measured=False) MUST be cleared on terminal F1050,
    #    while normal gauge_loss (no terminal view) preserves unmeasured watch and fresh post-terminal watch fires!
    writer2, edges2, tick = scheduler_fixture()
    short = writer2.short = ShortHorizon(frozenset(), writer2.scope.controls, lambda *a: None)
    epoch = writer2.control_epoch
    actor = TacticalActor(None, 'offline', None, {})
    actor.armed_epoch = epoch
    old_watch = Watch('d', Rectangle(left=120, top=80, right=900, bottom=890), 90, 900)
    actor.watch = old_watch

    # Normal gauge_loss (after=950, no terminal view) MUST NOT clear unmeasured watch!
    short.publish(1, None, allow_prompt=True)
    actor.apply(short, epoch, 1, 960, after=950, measuring=False)
    assert actor.watch is old_watch

    # Terminal confirmation at F1050 retires old policy and clears unmeasured watch (source=900 < 1050).
    writer2.pending = (1, Drive(view='pan', keys=[]))
    writer2.pending_source = (950, False)
    tick(1.0)
    for gen in writer2.retire_stale_actions_for_terminal_view(_sig(1050, 1.05, 1)):
        short.retire_stale_policy(gen, reason='prior_terminal_view')
    actor.apply(short, epoch, 1, 1050, after=writer2.visual.last_terminal_view, measuring=False)
    assert actor.watch is None

    # Gen2 re-enables allow_prompt at F1080: even direct offer_prompt with stale watch is rejected.
    short.publish(2, None, allow_prompt=True)
    writer2.pending = (2, Drive(view='pan', keys=[]))
    writer2.pending_source = (1080, False)
    tick(1.10, generation=2)
    stale_hit = KeyHit(old_watch, (10, 10), 0.9, 0.8, 1110)
    short.offer_prompt(stale_hit, NS(policy=2, frame=1110, ms=110), 1.11, epoch)
    tick(1.12, generation=2)
    assert edges2 == [] and list(short.history) == []

    # Fresh watch created AFTER terminal confirmation (source_frame=1080 >= 1050) fires cleanly!
    fresh_watch = Watch('d', Rectangle(left=120, top=80, right=900, bottom=890), 90, 1080)
    actor.watch = fresh_watch
    actor.apply(short, epoch, 2, 1120, after=writer2.visual.last_gauge_loss,
                terminal_after=writer2.visual.last_terminal_view, measuring=False)
    assert actor.watch is fresh_watch
    short.offer_prompt(KeyHit(fresh_watch, (10, 10), 0.9, 0.8, 1120), NS(policy=2, frame=1120, ms=120), 1.12, epoch)
    tick(1.13, generation=2)
    assert ('d', True) in edges2
