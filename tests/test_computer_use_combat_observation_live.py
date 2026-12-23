"""Live integration tests for Episode forecast suppression, LivePlan review discard, and thread recovery."""
from __future__ import annotations

from threading import Condition, Event, Thread
from time import perf_counter
from types import SimpleNamespace as NS

import numpy as np

from src.computer_use.fast_actor.learning.recording import Episode
from src.computer_use.fast_actor.live import Decision
from src.computer_use.fast_actor.live_session import LivePlan
from src.computer_use.realtime.action_space import ActionChunk, ChunkAction
from src.computer_use.realtime.capture import Frame
from src.computer_use.realtime.drive import Drive, DriveMatch
from src.computer_use.realtime.move_clock import Forecast, GuardPlan
from src.computer_use.realtime.policy import Box, Signal, Tuning
from src.runtime_cancellation import CancellationRequested
from tests.test_computer_use_combat_observation import make_meter, meter_frame
from tests.test_computer_use_live_cadence import scheduler_fixture


def test_episode_suppresses_forecasts_after_observation_loss_and_stays_noop_without_meter():
    """Calibrated Episode suppresses MoveClock forecasts once observation is lost; unmetered Episode is untouched."""
    meter = make_meter()
    ep = Episode((320, 160), meter, (), frozenset(), ['mouse_right', 'mouse_left', 's', 'd'])
    ep.short.publish(102, None, guard=GuardPlan(control='mouse_right', hold_ms=260, earliest_ms=220, latest_ms=40))

    clock_calls = []
    def fake_observe(frame, ms, segment, bgr, subjects=(), studies=()):
        clock_calls.append(frame)
        return Forecast(None, frame, ms, ms + 700, 0.35, 1.0, False,
                        source='impact', subject=1920, impact_key='7' * 32)
    ep.clock.observe = fake_observe
    ep.clock.peaks['dummy'] = 'stale_peak'
    ep.clock.phases.stage[1920] = (100, 800, None)

    vis = meter_frame(0.0)
    absent = meter_frame(None)
    for i in range(8):
        st = ep.sample(10 + i, 1000 + i * 50, vis, 102, combat_context=True)
        assert st.sample.level == 0.0 and st.forecast is not None
    assert not ep.observation_validity.is_lost

    lost_frame = None
    for i in range(15):
        fr = 50 + i
        st = ep.sample(fr, 1400 + i * 50, absent, 102, combat_context=True)
        if ep.observation_validity.is_lost and lost_frame is None:
            lost_frame = fr
            assert st.forecast is None
            assert ep.clock.peaks == {}
            assert ep.clock.phases.stage == {}
        elif lost_frame is not None:
            assert st.forecast is None
    assert lost_frame is not None
    assert all(f < lost_frame for f in clock_calls)

    ep_unmetered = Episode((320, 160), None, (), frozenset(), ['mouse_right'])
    assert ep_unmetered.observation_validity is None
    st = ep_unmetered.sample(1, 100, absent, 1, combat_context=True)
    assert st.sample.level is None


class _FakeDetector:
    def __init__(self, on_publish):
        self.generation = 0
        self.panorama = NS(estimate=None)
        self._on_publish = on_publish

    def prepare(self, frame, drive, catalog=None):
        return drive

    def publish(self, generation, patch):
        self.generation = generation
        self._on_publish(generation, patch)

    def record_motion(self, *args, **kwargs):
        pass


def _live_harness(controls: list[str], on_publish):
    writer, edges, _ = scheduler_fixture()
    writer.scope = NS(max_ms=None, area=Box(x=0, y=0, width=64, height=64), controls=controls)
    base = perf_counter()
    writer.clock = perf_counter
    writer.origin = base
    engine = NS(
        condition=Condition(), cancel=Event(), awaiting_foreground=False,
        latest_frame=None, signal=None, scheduler=writer, origin=base,
    )
    detector = _FakeDetector(on_publish)
    writer.detector = detector
    pixels = np.zeros((32, 32, 3), dtype=np.uint8)
    view = NS(scope=writer.scope, live_image=lambda frame: (f'f{frame.seq}', 'image/jpeg', 'AAAA'))

    def push_live(seq: int, captured: float):
        now = max(perf_counter(), captured)
        frame = Frame(seq=seq, captured=captured, arrived=now, pixels=pixels)
        sig = Signal(
            revision=1, seq=seq, captured=captured, arrived=now, since=base, streak=2,
            match=DriveMatch(score=1.0, x=0, y=0, scale=1.0, anchor_score=1.0,
                             generation=detector.generation, offset=None),
            controls=(),
        )
        with engine.condition:
            engine.latest_frame = frame
            engine.signal = sig
            writer.tick(sig, 1, Tuning(), lambda: False)
            engine.condition.notify_all()
        return sig

    return writer, edges, engine, detector, view, push_live


def _run_review_loop(plan: LivePlan, engine, detector, push_live, *, start_seq: int = 1, timeout: float = 2.5):
    worker = Thread(target=lambda: plan._review(engine, detector), daemon=True)
    worker.start()
    try:
        seq = start_seq
        deadline = perf_counter() + timeout
        while worker.is_alive() and perf_counter() < deadline:
            push_live(seq, perf_counter())
            seq += 1
            worker.join(timeout=0.015)
        assert not worker.is_alive()
    finally:
        engine.cancel.set()
        with engine.condition:
            engine.condition.notify_all()
        worker.join(timeout=1.0)


def test_end_to_end_live_plan_discards_in_flight_r160_p103_and_wakes_fresh_review():
    """End-to-end LivePlan._review: in-flight combat P103 from f15756 is discarded on observation_lost, 0 keys pressed."""
    published_gens: list[tuple[int, object]] = []
    writer, edges, engine, detector, view, push_live = _live_harness(
        ['w', 'a', 's', 'd', 'mouse_left', 'mouse_right'],
        lambda generation, patch: published_gens.append((generation, patch)),
    )

    review2_started = Event()
    release_review2 = Event()
    seen_prompts: list[str] = []
    cancel_seen: list[bool] = []

    def decide_live(*, prompt_text, images, controls, cancel, **kwargs):
        seen_prompts.append(prompt_text)
        call_no = len(seen_prompts)
        if call_no == 1:
            return Decision(
                kind='drive', summary='P102 active combat',
                drive=Drive(view='pan', keys=[], review_ms=10, button='mouse_right', hold_ms=120, interval_ms=300,
                            chunk=ActionChunk(steps=[ChunkAction(control='mouse_right', duration_ms=1200)])),
            )
        if call_no == 2:
            review2_started.set()
            assert release_review2.wait(timeout=3.0)
            cancel_seen.append(cancel.is_set())
            return Decision(
                kind='drive', summary='stale P103 combat chunk from pre-loss frame', defer_guard=True,
                drive=Drive(view='pan', keys=[], chunk=ActionChunk(steps=[
                    ChunkAction(control='s', duration_ms=150),
                    ChunkAction(control='d', at_ms=180, duration_ms=150),
                    ChunkAction(control='mouse_left', at_ms=360, duration_ms=80),
                ])),
            )
        return Decision(kind='blocked', summary='fresh post-loss review observed screen change')

    plan = LivePlan(view, NS(decide_live=decide_live), 'defeat boss', [], budget=5, trace=[], hud=None)

    def run_worker():
        try:
            plan._review(engine, detector)
        except CancellationRequested:
            if not engine.cancel.is_set():
                raise

    worker = Thread(target=run_worker, daemon=True)
    worker.start()
    try:
        push_live(15640, perf_counter())
        deadline = perf_counter() + 2.0
        while not published_gens and perf_counter() < deadline:
            push_live(15645, perf_counter())

        t0 = perf_counter()
        push_live(15700, t0)
        assert writer.generation == 1 and 'mouse_right' in writer.down

        push_live(15756, t0 + 0.03)
        assert review2_started.wait(timeout=2.0)

        sig_loss = push_live(15789, perf_counter())
        with engine.condition:
            writer.retire_combat_policy(sig_loss)
            engine.condition.notify_all()

        push_live(15790, perf_counter())
        assert writer.down == set()

        release_review2.set()

        seq = 15791
        while worker.is_alive() and perf_counter() < t0 + 3.0:
            push_live(seq, perf_counter())
            seq += 1
            worker.join(timeout=0.015)

        assert not worker.is_alive()
        assert cancel_seen == [True]
        assert writer.reviews_discarded >= 1
        assert plan.status == 'blocked'
        assert len(seen_prompts) == 3
        assert 'observation_lost' in seen_prompts[-1]
        assert any('superseded by observation_lost' in line for line in plan.trace)
        assert ('s', True) not in edges
        assert ('d', True) not in edges
        assert ('mouse_left', True) not in edges
    finally:
        engine.cancel.set()
        release_review2.set()
        with engine.condition:
            engine.condition.notify_all()
        worker.join(timeout=1.0)


def test_live_plan_does_not_classify_directional_or_attached_traversal_chunks_as_combat():
    """LivePlan._review publishes pending_source combat=False for pure directional and travel+chunk drives."""
    seen_pending_sources: list[tuple[int, bool] | None] = []
    writer, edges, engine, detector, view, push_live = _live_harness(
        ['w', 'a', 's', 'd', 'shift'],
        lambda generation, patch: seen_pending_sources.append(writer.pending_source),
    )
    calls = 0

    def decide_live(**kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            return Decision(
                kind='drive',
                summary='offline directional step',
                drive=Drive(view='pan', keys=[], travel=False, review_ms=10,
                            chunk=dict(steps=[dict(control='d', duration_ms=450)])),
            )
        if calls == 2:
            return Decision(
                kind='drive',
                summary='R166 P6 traversal with attached shift chunk',
                drive=Drive(view='pan', keys=['w'], travel=True, review_ms=10,
                            chunk=dict(steps=[dict(control='shift', duration_ms=120)])),
            )
        return Decision(kind='done', summary='finished steps')

    plan = LivePlan(view, NS(decide_live=decide_live), 'step right then sprint forward', [], budget=5, trace=[], hud=None)
    _run_review_loop(plan, engine, detector, push_live)
    assert plan.status == 'completed'
    assert len(seen_pending_sources) >= 2
    assert seen_pending_sources[0][1] is False and seen_pending_sources[1][1] is False
    assert ('d', True) in edges and ('w', True) in edges and ('shift', True) in edges


def test_live_plan_expires_pre_loss_defer_guard_chunk_captured_in_combat():
    """R160 P103 safety net: a defer_guard=True chunk captured in active combat expires on observation_lost."""
    writer, edges, engine, detector, view, push_live = _live_harness(
        ['s', 'd', 'mouse_left', 'mouse_right'], lambda generation, patch: None,
    )
    calls = 0

    def decide_live(**kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            return Decision(
                kind='drive', summary='P102 active combat',
                drive=Drive(view='pan', keys=[], review_ms=10, button='mouse_right', hold_ms=100, interval_ms=300),
            )
        if calls == 2:
            with engine.condition:
                writer.visual.last_observation_loss = 9999
            return Decision(
                kind='drive', summary='stale P103 defer_guard chunk', defer_guard=True,
                drive=Drive(view='pan', keys=[], chunk=ActionChunk(steps=[ChunkAction(control='s', duration_ms=120)])),
            )
        return Decision(kind='blocked', summary='fresh post-loss review')

    plan = LivePlan(view, NS(decide_live=decide_live), 'defeat boss', [], budget=4, trace=[], hud=None)
    _run_review_loop(plan, engine, detector, push_live, start_seq=100)
    assert plan.status == 'blocked'
    assert any(p['reason'] == 'observation_lost' for p in plan.expired_plans)
    assert ('s', True) not in edges


def test_episode_observe_thread_retires_combat_and_allows_post_loss_fresh_combat_policy():
    """Verify Episode.observe() end-to-end under engine.condition: loss retirement, forecast stop, and fresh recovery."""
    meter = make_meter()
    ep = Episode((320, 160), meter, (), frozenset(), ['w', 's', 'd', 'mouse_left', 'mouse_right'])
    writer, _, _ = scheduler_fixture()
    writer.scope = NS(
        max_ms=None,
        area=Box(x=0, y=0, width=320, height=160),
        controls=['w', 's', 'd', 'mouse_left', 'mouse_right'],
    )
    writer.short = ep.short
    base = 100.0
    writer.origin = base

    ep.short.publish(102, None, guard=GuardPlan(control='mouse_right', hold_ms=260, earliest_ms=220, latest_ms=40))
    writer.pending = (102, Drive(
        view='pan', keys=[],
        chunk=ActionChunk(steps=[ChunkAction(control='mouse_right', duration_ms=1200)]),
    ))
    writer.pending_source = (100, True)

    engine = NS(
        condition=Condition(), cancel=Event(),
        latest_frame=None, signal=None, scheduler=writer, origin=base,
    )
    detector = NS(
        viewport=lambda pixels: pixels,
        prompt_viewport=lambda pixels: pixels,
        panorama=NS(estimate=None),
        publish=lambda gen, patch: None,
        record_motion=lambda *a, **kw: None,
    )
    writer.detector = detector

    forecast_frames = []
    def fake_clock(frame, ms, segment, bgr, subjects=(), studies=()):
        forecast_frames.append(frame)
        return Forecast(None, frame, ms, ms + 700, 0.35, 1.0, False,
                        source='impact', subject=1920, impact_key='8' * 32)
    ep.clock.observe = fake_clock

    worker = Thread(target=lambda: ep.observe(engine, detector), daemon=True)
    worker.start()

    def step(seq: int, offset_s: float, img: np.ndarray, gen: int = 102):
        ts = base + offset_s
        writer.clock = lambda: ts
        frame = Frame(seq=seq, captured=ts, arrived=ts, pixels=img)
        sig = Signal(
            revision=1, seq=seq, captured=ts, arrived=ts, since=base, streak=2,
            match=DriveMatch(score=1.0, x=0, y=0, scale=1.0, anchor_score=1.0, generation=gen, offset=None),
            controls=(),
        )
        with engine.condition:
            writer.tick(sig, 1, Tuning(), lambda: False)
            engine.latest_frame = frame
            engine.signal = sig
            engine.condition.notify_all()
        deadline = perf_counter() + 2.0
        while perf_counter() < deadline:
            with engine.condition:
                if ep.latest is not None and ep.latest.sample.frame >= seq:
                    return ep.latest
            Event().wait(0.005)
        raise AssertionError(f'Episode.observe did not process frame {seq}')

    try:
        vis_zero = meter_frame(0.0)
        absent = meter_frame(None)

        for i in range(8):
            step(110 + i, 1.00 + i * 0.05, vis_zero, gen=102)
        assert 'mouse_right' in writer.down
        assert not ep.observation_validity.is_lost

        for i in range(13):
            step(200 + i, 1.45 + i * 0.05, absent, gen=102)
        assert ep.observation_validity.is_lost is True
        assert writer.visual.last_observation_loss >= 200
        assert ep.short.guard is None and not ep.short.combat_active
        assert writer.down == set()

        forecasts_at_loss = len(forecast_frames)
        for i in range(4):
            step(250 + i, 2.15 + i * 0.05, absent, gen=102)
        assert len(forecast_frames) == forecasts_at_loss

        fresh_src = writer.visual.last_observation_loss + 5
        with engine.condition:
            ep.short.publish(104, None, guard=GuardPlan(control='mouse_right', hold_ms=150, earliest_ms=200, latest_ms=60))
            writer.pending = (104, Drive(view='pan', keys=[], button='mouse_left'))
            writer.pending_source = (fresh_src, True)
        step(260, 2.40, absent, gen=104)
        assert writer.generation == 104
        assert not ep.observation_validity.is_lost
        assert len(forecast_frames) > forecasts_at_loss
    finally:
        engine.cancel.set()
        with engine.condition:
            engine.condition.notify_all()
        worker.join(timeout=2.0)
        assert not worker.is_alive()
