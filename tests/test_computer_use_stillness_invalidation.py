"""Regression tests separating immediate stillness review invalidation from post-detour wake."""
from __future__ import annotations

from threading import Condition, Event, Thread
from time import perf_counter
from types import SimpleNamespace as NS

import numpy as np

from src.computer_use.fast_actor.learning.recording import Episode
from src.computer_use.fast_actor.live import Decision
from src.computer_use.fast_actor.live_session import LivePlan
from src.computer_use.realtime.action_space import CombatReflex
from src.computer_use.realtime.capture import Frame
from src.computer_use.realtime.color_cues import CueEdge
from src.computer_use.realtime.drive import Drive, DriveMatch
from src.computer_use.realtime.gauge import GaugeReading
from src.computer_use.realtime.move_clock import GuardPlan
from src.computer_use.realtime.policy import Box, Signal, Tuning
from src.computer_use.realtime.short_horizon import ShortHorizon
from src.computer_use.realtime.visual_events import VisualEvents
from src.runtime_cancellation import CancellationRequested
from tests.test_computer_use_live_cadence import REGION, RULES, scheduler_fixture


DETOUR = dict(steps=[dict(control='d', duration_ms=400)])


def _push(writer, ts: float, *, generation: int = 1, stuck: bool = False, delay: float = 0.0,
          seq: int | None = None, cue: int | None = None, gauge: GaugeReading | None = None,
          status_revision: int = 0, offset: float | None = None):
    original, now = writer.clock, ts + delay
    writer.clock = lambda: now
    match = DriveMatch(
        score=1.0, x=0, y=0, scale=1.0, anchor_score=1.0, generation=generation, offset=offset,
        stuck=stuck, status_revision=status_revision,
        cue_edges=() if cue is None else (CueEdge(cue),), gauge=gauge,
    )
    signal = Signal(
        revision=1, seq=round(ts * 1000) if seq is None else seq,
        captured=ts, arrived=now, since=1.0, streak=2, match=match, controls=(),
    )
    try:
        writer.tick(signal, 1, Tuning(), lambda: False)
    finally:
        writer.clock = original
    return signal


def _start_detour(**drive_opts):
    writer, edges, _ = scheduler_fixture()
    writer.pending = (1, Drive(view='pan', keys=['w'], travel=True, on_stillness=DETOUR,
                               stillness_resume=True, **drive_opts))
    _push(writer, 1.00)
    _push(writer, 1.60, stuck=True)
    assert writer.down == {'d'} and writer.awaiting_feedback_frame(1.70) is True
    return writer, edges


def test_round160_old_frame_proposal_cannot_preempt_stillness_detour():
    """Reproduce r160: f2239 starts before stillness, f2319 triggers reflex:stillness, f2239 finishes mid-detour."""
    writer, edges, _ = scheduler_fixture()
    writer.pending = (15, Drive(view='pan', keys=['w'], travel=True, on_stillness=DETOUR))
    _push(writer, 40.000, generation=15, seq=2220)
    assert writer.down == {'w'}

    # Frame f2239 (40.308s) begins VLM review holding pre-stillness review token E0.
    in_flight_review = writer.visual.review
    assert not in_flight_review.is_set()
    _push(writer, 40.758, generation=15, seq=2264, stuck=False)
    assert not in_flight_review.is_set()

    # Stillness triggers local detour at 41.682s (17ms capture delay): immediately retire E0 without waking early.
    _push(writer, 41.665, generation=15, seq=2319, stuck=True, delay=0.017)
    assert writer.down == {'d'} and edges[-2:] == [('w', False), ('d', True)]
    assert in_flight_review.is_set() and not writer.control_epoch.is_set()
    assert writer.visual.superseded_by == 'stillness'
    assert writer.visual.expired(2239, measuring=False, tracking=False) == 'stillness'
    post_stillness_review = writer.visual.review
    assert not post_stillness_review.is_set()
    assert writer.visual.urgent is False
    assert writer.awaiting_feedback_frame(41.760) is True
    assert writer.applied_seq == 2319

    # Mid-detour (41.860s): detour remains active and VLM stays gated.
    _push(writer, 41.845, generation=15, seq=2330, stuck=False, delay=0.015)
    assert writer.down == {'d'} and writer.visual.urgent is False and writer.awaiting_feedback_frame(41.860) is True

    # At now=42.085 (detour ended at 42.082), a pre-completion capture (42.070 < 42.082) still cannot wake VLM.
    _push(writer, 42.070, generation=15, seq=2339, stuck=False, delay=0.015)
    assert writer.down == set() and writer.visual.urgent is False and writer.awaiting_feedback_frame(42.070) is True

    # Fresh frame captured >= 42.082 wakes VLM cleanly without rotating E1 again.
    _push(writer, 42.086, generation=15, seq=2340, stuck=False, delay=0.010)
    assert writer.visual.urgent is True and writer.awaiting_feedback_frame(42.086) is False
    assert writer.visual.review is post_stillness_review and not post_stillness_review.is_set()
    assert writer.visual.expired(2340, measuring=False, tracking=False) is None
    assert any(ev['kind'] == 'stillness' and ev['effect'] == 'stillness_response' for ev in writer.visual.pending())


def test_live_plan_discards_in_flight_pre_stillness_review_and_waits_for_post_detour_frame():
    """End-to-end LivePlan._review + ObservationHistory.next_frame + DriveScheduler timing test."""
    writer, edges, _ = scheduler_fixture()
    writer.scope = NS(max_ms=None, area=Box(x=0, y=0, width=64, height=64), controls=['w', 'a', 's', 'd', 'shift'])
    base = perf_counter()
    writer.clock, writer.origin = perf_counter, base
    engine = NS(condition=Condition(), cancel=Event(), awaiting_foreground=False,
                latest_frame=None, signal=None, scheduler=writer, origin=base)
    pixels = np.zeros((32, 32, 3), dtype=np.uint8)
    published_gens: list[int] = []

    class FakeDetector:
        generation = 0

        def prepare(self, frame, drive, catalog=None):
            return drive

        def publish(self, generation, patch):
            self.generation = generation
            published_gens.append(generation)

    detector = FakeDetector()
    view = NS(scope=writer.scope, live_image=lambda frame: (f'f{frame.seq}', 'image/jpeg', 'AAAA'))
    review2_started, release_review2 = Event(), Event()
    review2_cancel_seen: list[bool] = []
    seen_prompts: list[str] = []

    def decide_live(*, prompt_text, images, controls, cancel, **kwargs):
        seen_prompts.append(prompt_text)
        if len(seen_prompts) == 1:
            return Decision(
                kind='drive', summary='travel with local detour',
                drive=Drive(view='pan', keys=['w'], travel=True, review_ms=10,
                            on_stillness=dict(steps=[dict(control='d', duration_ms=220)])),
            )
        if len(seen_prompts) == 2:
            review2_started.set()
            assert release_review2.wait(timeout=3.0)
            review2_cancel_seen.append(cancel.is_set())
            # Simulate a response returning right after stillness fired on the old frame.
            return Decision(kind='drive', summary='stale sprint from old frame',
                            drive=Drive(view='pan', keys=['w', 'shift'], travel=True))
        return Decision(kind='done', summary='post-detour fresh frame observed')

    plan = LivePlan(view, NS(decide_live=decide_live), 'reach exit', [], budget=5, trace=[], hud=None)

    def push_live(seq: int, captured: float, *, stuck: bool = False):
        now = max(perf_counter(), captured)
        frame = Frame(seq=seq, captured=captured, arrived=now, pixels=pixels)
        match = DriveMatch(score=1.0, x=0, y=0, scale=1.0, anchor_score=1.0,
                           generation=detector.generation, offset=None, stuck=stuck)
        sig = Signal(revision=1, seq=seq, captured=captured, arrived=now, since=base, streak=2,
                     match=match, controls=())
        with engine.condition:
            engine.latest_frame, engine.signal = frame, sig
            writer.tick(sig, 1, Tuning(), lambda: False)
            engine.condition.notify_all()

    def run_worker():
        try:
            plan._review(engine, detector)
        except CancellationRequested:
            if not engine.cancel.is_set():
                raise

    worker = Thread(target=run_worker, daemon=True)
    worker.start()
    try:
        push_live(1, perf_counter())
        deadline = perf_counter() + 2.0
        while not published_gens and perf_counter() < deadline:
            push_live(2, perf_counter())

        t0 = perf_counter()
        push_live(5, t0)
        assert writer.generation == 1 and writer.down == {'w'}
        push_live(10, t0 + 0.03)
        assert review2_started.wait(timeout=2.0)

        with engine.condition:
            writer._policy_started_at = t0 - 0.60
            writer.travel.held_since = t0 - 0.60

        t_still = perf_counter()
        push_live(20, t_still, stuck=True)
        assert writer.down == {'d'}

        # Release stale Review #2 mid-detour: must see cancel=True, be discarded, and never set pending.
        release_review2.set()
        mid_seq = 21
        while perf_counter() < t_still + 0.14:
            push_live(mid_seq, perf_counter(), stuck=False)
            mid_seq += 1
        assert review2_cancel_seen == [True]
        assert writer.reviews_discarded == 1 and writer.down == {'d'}
        assert ('shift', True) not in edges and len(seen_prompts) == 2
        assert any('superseded by stillness' in line for line in plan.trace)

        while worker.is_alive() and perf_counter() < t_still + 2.0:
            push_live(mid_seq, perf_counter(), stuck=False)
            mid_seq += 1
            worker.join(timeout=0.015)

        assert not worker.is_alive() and plan.status == 'completed'
        assert len(seen_prompts) == 3 and 'stillness_response' in seen_prompts[-1]
        assert ('shift', True) not in edges and published_gens == [1]
    finally:
        engine.cancel.set()
        release_review2.set()
        with engine.condition:
            engine.condition.notify_all()
        worker.join(timeout=1.0)


def test_prior_non_combat_urgent_flag_cannot_bypass_active_stillness_detour_wait():
    """A pre-stillness urgent event (e.g., tracking_diverged) must not cut short the detour wait."""
    writer, _, _ = scheduler_fixture()
    writer.device.relative = lambda dx, dy: None
    writer.pending = (1, Drive(view='track', keys=['w'], travel=True,
                               target=Box(x=10, y=10, width=16, height=16), on_stillness=DETOUR))
    _push(writer, 1.00, offset=0.0)
    writer.camera.sent = lambda *args: True
    _push(writer, 1.05, offset=0.4)
    assert writer.aim_disabled is True and writer.visual.urgent is True and writer.down == {'w'}

    _push(writer, 1.60, stuck=True, offset=0.4)
    assert writer.down == {'d'} and writer.awaiting_feedback_frame(1.75) is True

    _push(writer, 2.05, stuck=False, offset=0.4)
    assert writer.awaiting_feedback_frame(2.05) is False and writer.visual.urgent is True


def test_combat_takeover_preempts_stillness_wait_immediately():
    """Boss gauge entry, refresh/non-refresh cues, status hit, or short guard immediately yields stillness wait."""
    # 1) Boss gauge entry during detour.
    writer, edges = _start_detour(
        on_gauge=dict(region=REGION, action=dict(steps=[dict(control='mouse_left', duration_ms=120)], repeat=True)),
    )
    _push(writer, 1.72, gauge=GaugeReading(1.0, True, 1.70))
    assert writer.reactions.gauge_fired is True and writer.chunks.base.reason == 'gauge'
    assert writer._stillness_wake_at is None and writer._stillness_resume_pending is False
    assert writer.visual.superseded_by == 'gauge' and writer.awaiting_feedback_frame(1.73) is False
    _push(writer, 2.05, gauge=GaugeReading(1.0, True, 1.70))
    assert ('mouse_left', True) in edges

    # 2) Combat cue with refresh_review=True during detour.
    writer, _ = _start_detour(cues=[dict(RULES[0], hold_ms=150, refresh_review=True)])
    _push(writer, 1.72, cue=0)
    assert writer.down == {'a'} and writer.visual.superseded_by == 'cue'
    assert writer._stillness_wake_at is None and writer._stillness_resume_pending is False
    assert writer.awaiting_feedback_frame(1.73) is False

    # 3) Status change / damage taken during detour.
    writer, _ = _start_detour()
    writer.reactions.config = CombatReflex(on_hit='continue')
    _push(writer, 1.72, status_revision=1)
    assert writer._stillness_wake_at is None and writer._stillness_resume_pending is False
    assert writer.visual.urgent is True and writer.awaiting_feedback_frame(1.73) is False

    # 4) Non-refresh combat cue preempting reflex:stillness during detour.
    writer, _ = _start_detour(cues=[dict(RULES[0], hold_ms=150, refresh_review=False)])
    _push(writer, 1.72, cue=0)
    assert writer.down == {'a'} and writer._stillness_wake_at is None and writer._stillness_resume_pending is False
    assert writer.awaiting_feedback_frame(1.73) is False

    # 5) Armed short guard during detour.
    writer, _ = _start_detour()
    writer.scope.controls.append('mouse_right')
    writer.short = ShortHorizon(frozenset(), writer.scope.controls, lambda *a: None)
    writer.short.publish(1, None, guard=GuardPlan(control='mouse_right', hold_ms=120, earliest_ms=180, latest_ms=90))
    _push(writer, 1.72)
    assert writer._stillness_wake_at is None and writer._stillness_resume_pending is False


def test_confirmed_damage_without_standby_preempts_stillness_wait_and_blocks_stale_resume():
    """Real Episode._on_confirmed_loss without standby guard wakes immediately and cancels stale resume."""
    writer, _ = _start_detour()
    writer.short = ShortHorizon(frozenset(), writer.scope.controls, lambda *a: None)
    writer.short.publish(1, None)  # No standby guard: guard=None, combat_active=False.
    engine = NS(condition=Condition())
    sig = _push(writer, 1.72)
    assert writer.awaiting_feedback_frame(1.72) is True

    # Stale-generation damage must NOT bypass the active generation's stillness wait.
    with engine.condition:
        Episode._on_confirmed_loss(
            NS(losses=[], short=writer.short, _damage_refreshed_gen=0),
            NS(decline_from=None), sig, 0, writer, engine,
        )
    assert writer.short.combat_active is False and writer.awaiting_feedback_frame(1.72) is True

    # Same-generation confirmed damage without standby preempts immediately (even before next tick).
    with engine.condition:
        Episode._on_confirmed_loss(
            NS(losses=[], short=writer.short, _damage_refreshed_gen=0),
            NS(decline_from=None), sig, 1, writer, engine,
        )
    assert writer.visual.urgent is True and writer.visual.superseded_by == 'damage'
    assert writer.short.combat_active is True and writer.short.guard is None
    assert writer.awaiting_feedback_frame(1.72) is False

    # On next tick, stillness wait and resume are cleared so stale travel keys never auto-resume at t>=2.0.
    _push(writer, 1.73)
    assert writer._stillness_wake_at is None and writer._stillness_resume_pending is False
    assert writer.awaiting_feedback_frame(1.73) is False
    writer.review_snapshot(1.73)
    _push(writer, 2.05)
    assert 'w' not in writer.down and writer.travel.resumed is False
    assert not any(ev['kind'] == 'stillness' for ev in writer.visual.history)


def test_cancellation_and_focus_loss_preserve_semantics_during_stillness_detour():
    """Real cancellation and focus loss remain intact while stillness wait is active."""
    writer, _, _ = scheduler_fixture()
    writer.pending = (1, Drive(view='pan', keys=['w'], travel=True, on_stillness=DETOUR))
    _push(writer, 1.00)
    epoch, review = writer.control_epoch, writer.visual.review
    _push(writer, 1.60, stuck=True)
    assert review.is_set() and not epoch.is_set() and writer.down == {'d'}

    # Focus loss releases held inputs without deadlocking recovery on focus return.
    writer.suspend(1.70)
    assert writer.down == set() and writer.paused_at == 1.70 and writer.awaiting_feedback_frame(1.75) is False
    _push(writer, 2.50, stuck=False)
    assert writer.paused_at is None and writer._stillness_wake_at is None and writer.visual.urgent is True

    # Real cancellation still stops the writer cleanly.
    writer.clock = lambda: 2.55
    sig = Signal(revision=1, seq=2550, captured=2.55, arrived=2.55, since=1.0, streak=2,
                 match=DriveMatch(score=1.0, x=0, y=0, scale=1.0, anchor_score=1.0, generation=1, offset=None),
                 controls=())
    writer.tick(sig, 1, Tuning(), lambda: True)
    assert writer.stop_reason == 'cancelled'
    writer.release()
    assert epoch.is_set()


def test_secondary_stillness_after_resume_never_starves_post_detour_review():
    """Second wall stop after stillness_resume brakes cleanly without cancelling or expiring post-detour review."""
    writer, _, _ = scheduler_fixture()
    writer.device.relative = lambda dx, dy: None
    writer.pending = (1, Drive(
        view='pan', keys=['w'], travel=True,
        on_stillness=dict(steps=[dict(control='s', duration_ms=300)]),
        stillness_yaw=1200, stillness_resume=True,
    ))
    _push(writer, 1.00)
    pre_stillness_review = writer.visual.review

    # 1st wall hit at 1.60 -> invalidates pre-stillness review, defers wake until 2.05.
    _push(writer, 1.60, stuck=True)
    assert pre_stillness_review.is_set() and writer.visual.urgent is False
    assert writer.visual.expired(1500, measuring=False, tracking=False) == 'stillness'
    post_detour_review = writer.visual.review

    # At 2.05 with capture delay (captured=2.03 < 2.05): travel resumes promptly, VLM waits for fresh frame.
    _push(writer, 2.03, stuck=False, delay=0.025)
    assert 'w' in writer.down and writer.travel.resumed is True
    assert writer.visual.urgent is False and writer.awaiting_feedback_frame(2.03) is True

    # Fresh post-detour frame at 2.06 wakes VLM cleanly on E1.
    _push(writer, 2.06, stuck=False)
    assert writer.visual.urgent is True and writer.visual.review is post_detour_review
    assert not post_detour_review.is_set()
    writer.review_snapshot(2.06)
    assert writer.visual.urgent is False

    # 2nd wall hit at 4.00 while post-detour review (f2060) is in flight -> brake without starving review!
    _push(writer, 4.00, stuck=True)
    assert writer.down == set() and writer.travel.stopped is True and writer.stats()['stillness_stops'] == 2
    assert not post_detour_review.is_set() and writer.visual.urgent is False
    assert writer.visual.expired(2060, measuring=False, tracking=False) is None


def test_original_cooldown_and_non_detour_stillness_preserved():
    """Non-detour stillness still invalidates and wakes immediately; review_delay_ms and VisualEvents stay intact."""
    visual = VisualEvents()
    r0 = visual.review
    visual.publish('damage', NS(seq=1100), 1, effect='entered_combat', urgent=True, refresh_review=False)
    cursor = visual.count
    visual.invalidate_review('stillness', frame=1200)
    assert r0.is_set() and not visual.review.is_set() and visual.urgent is True
    assert visual.superseded_by == 'stillness'
    assert visual.has_urgent_combat_since(cursor, policy=1) is False
    visual.publish('damage', NS(seq=1250), 0, effect='entered_combat', urgent=True, refresh_review=False)
    assert visual.has_urgent_combat_since(cursor, policy=1) is False
    visual.publish('damage', NS(seq=1260), 1, effect='entered_combat', urgent=True, refresh_review=True)
    assert visual.has_urgent_combat_since(cursor, policy=1) is True
    assert visual.expired(1199, measuring=False, tracking=False) == 'stillness'
    assert visual.expired(1200, measuring=False, tracking=False) is None

    writer, _, _ = scheduler_fixture()
    writer.pending = (1, Drive(view='pan', keys=['w'], travel=True))
    _push(writer, 1.00)
    assert writer.awaiting_feedback_frame(1.25) is True and writer.awaiting_feedback_frame(1.55) is False
    r1 = writer.visual.review
    _push(writer, 1.60, stuck=True)
    assert r1.is_set() and writer.visual.urgent is True and writer.awaiting_feedback_frame(1.61) is False
    assert writer.visual.history[-1]['refresh_review'] is True and writer.visual.history[-1]['urgent'] is True
