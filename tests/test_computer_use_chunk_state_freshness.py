"""Offline tests for explicit state-dependent one-shot chunks and causal timing feedback."""
from __future__ import annotations

from threading import Condition, Event, Thread
from time import perf_counter
from types import SimpleNamespace as NS

import pytest
from pydantic import ValidationError

from src.computer_use.fast_actor.learning.attempt import Attempt
from src.computer_use.fast_actor.learning.receipt import local_timing
from src.computer_use.fast_actor.learning.recording import Episode
from src.computer_use.fast_actor.live import Decision, live_tool
from src.computer_use.fast_actor.live_prompt import LIVE_ACTOR_INSTRUCTIONS
from src.computer_use.fast_actor.live_session import LivePlan
from src.computer_use.realtime.action_space import ActionChunk, ChunkAction
from src.computer_use.realtime.capture import Frame
from src.computer_use.realtime.directions import STANDARD
from src.computer_use.realtime.drive import Drive, DriveMatch
from src.computer_use.realtime.move_clock import GuardPlan
from src.computer_use.realtime.policy import Box, Signal, Tuning
from src.computer_use.realtime.resource_signal import Loss
from src.computer_use.realtime.visual_events import ConfirmedStateChange
from tests.test_computer_use_combat_intent_and_retirement import _make_attempt
from tests.test_computer_use_combat_observation import make_meter, meter_frame
from tests.test_computer_use_combat_observation_live import _live_harness
from tests.test_computer_use_live_cadence import RULES, scheduler_fixture

CONTROLS = ['w', 'a', 's', 'd', 'space', 'mouse_left', 'mouse_right']
GUARD = GuardPlan(control='mouse_right', hold_ms=200, earliest_ms=220, latest_ms=60, interrupt=True)
FINITE_STRIKE = ActionChunk(steps=[ChunkAction(control='mouse_left', at_ms=0, duration_ms=90)])
DELAYED_STRIKE = ActionChunk(steps=[ChunkAction(control='mouse_left', at_ms=300, duration_ms=90)])
TWO_STEP_STRIKE = ActionChunk(steps=[
    ChunkAction(control='mouse_left', at_ms=0, duration_ms=90),
    ChunkAction(control='space', at_ms=150, duration_ms=90),
])
REPEATING_LOOP = ActionChunk(steps=[ChunkAction(control='mouse_left', at_ms=0, duration_ms=90)], repeat=True)


def _sig(seq: int, t: float, gen: int, *, status_revision: int = 0, cue_edges=()) -> Signal:
    return Signal(
        revision=1, seq=seq, captured=t, arrived=t, since=1.0, streak=2,
        match=DriveMatch(
            score=1.0, x=0, y=0, scale=1.0, anchor_score=1.0, generation=gen,
            offset=None, status_revision=status_revision, cue_edges=cue_edges,
        ),
        controls=(),
    )


def _push(writer, t: float, *, gen: int, seq: int, status_revision: int = 0, cue_edges=()):
    writer.clock = lambda: t
    sig = _sig(seq, t, gen, status_revision=status_revision, cue_edges=cue_edges)
    writer.tick(sig, 1, Tuning(), lambda: False)
    return sig


def _setup_writer():
    writer, edges, _ = scheduler_fixture()
    writer.scope = NS(max_ms=None, area=Box(x=0, y=0, width=128, height=72), controls=CONTROLS)
    ep = Episode((128, 72), None, (), frozenset(), CONTROLS)
    ep.short.standby_guard = GUARD
    writer.short = ep.short
    engine = NS(condition=Condition())
    return writer, edges, ep, engine


def test_chunk_requires_unchanged_contract_and_schema_boundaries():
    # Valid on finite chunk; rejected without chunk or on repeating chunk.
    valid = Drive(view='pan', keys=['a'], chunk=FINITE_STRIKE, chunk_requires_unchanged=True)
    assert valid.chunk_requires_unchanged is True
    with pytest.raises(ValidationError, match='finite chunk'):
        Drive(view='pan', keys=[], chunk_requires_unchanged=True)
    with pytest.raises(ValidationError, match='finite chunk'):
        Drive(view='pan', keys=[], chunk=REPEATING_LOOP, chunk_requires_unchanged=True)

    full_tool = live_tool(CONTROLS, learning=True, meter=True, in_combat=True)
    drive_props = full_tool['parameters']['properties']['drive']['properties']
    assert 'chunk_requires_unchanged' in drive_props
    assert 'repeat=false' in drive_props['chunk_requires_unchanged']['description']

    cam_only = live_tool(['move_relative'], learning=True, meter=True, in_combat=True)
    assert 'chunk_requires_unchanged' not in cam_only['parameters']['properties']['drive']['properties']
    assert 'chunk_requires_unchanged' in LIVE_ACTOR_INSTRUCTIONS
    assert 'policy_timing' in LIVE_ACTOR_INSTRUCTIONS


def test_before_capture_and_no_hit_execute_state_dependent_chunk_normally():
    writer, edges, ep, engine = _setup_writer()
    writer.origin = 0.0
    ep.short.publish(1, None, guard=GUARD, captured_ms=500)
    writer.pending = (1, Drive(view='pan', keys=[]))
    writer.pending_source = (50, True)
    writer.pending_observed_ms = 500
    _push(writer, 0.60, gen=1, seq=60)

    # Confirmed hit strictly BEFORE policy 2's source frame (80 < 100).
    loss_before = Loss(frame=79, at_ms=790, confirmed_ms=800, before=0.9, after=0.7)
    with engine.condition:
        ep._on_confirmed_loss(loss_before, _sig(80, 0.80, 1), 1, writer, engine)

    ep.short.publish(2, None, guard=GUARD, captured_ms=1000)
    writer.pending = (2, Drive(view='pan', keys=['a'], chunk=FINITE_STRIKE, chunk_requires_unchanged=True))
    writer.pending_source = (100, True)
    writer.pending_observed_ms = 1000
    _push(writer, 1.20, gen=2, seq=120)

    assert ('a', True) in edges
    assert ('mouse_left', True) in edges
    timing = writer.review_snapshot(1.25)['policy_timing']
    assert timing['policy'] == 2
    assert timing['source_frame'] == 100
    assert timing['observed_ms'] == 1000
    assert timing['activated_ms'] == 1200
    assert timing['first_chunk_press_ms'] == 1200
    assert timing['chunk_outcome'] == 'started'
    assert 'confirmed_changes' not in timing

    # Release P2's 90ms strike before activating no-hit policy 3.
    _push(writer, 1.35, gen=2, seq=135)
    edges.clear()
    ep.short.publish(3, None, guard=GUARD, captured_ms=1500)
    writer.pending = (3, Drive(view='pan', keys=[], chunk=FINITE_STRIKE, chunk_requires_unchanged=True))
    writer.pending_source = (150, True)
    writer.pending_observed_ms = 1500
    _push(writer, 1.60, gen=3, seq=160)
    assert ('mouse_left', True) in edges
    assert writer.review_snapshot(1.65)['policy_timing']['chunk_outcome'] == 'started'


def test_after_capture_before_activation_skips_only_marked_chunk_and_preserves_rest():
    """Reproduces R181 P45 timeline: observed 208769 -> confirmed 210253 -> activated 211009."""
    writer, edges, ep, engine = _setup_writer()
    writer.origin = 0.0
    ep.short.publish(44, None, guard=GUARD, captured_ms=206000)
    writer.pending = (44, Drive(view='pan', keys=[]))
    writer.pending_source = (11200, True)
    writer.pending_observed_ms = 206000
    _push(writer, 206.500, gen=44, seq=11250)

    # In-flight long decision took frame 11372 (208769ms); hit confirmed at frame 11453 (210253ms) under P44.
    review_event = writer.visual.review
    loss = Loss(frame=11452, at_ms=210102, confirmed_ms=210253, before=0.725, after=0.4625)
    with engine.condition:
        ep._on_confirmed_loss(loss, _sig(11453, 210.253, 44), 44, writer, engine)
    # Armed guard must NOT cancel the in-flight review (no starvation).
    assert not review_event.is_set()

    # Late-arriving P45 includes movement key, explicit guard, on_loss, and a state-dependent strike chunk.
    on_loss_dodge = ActionChunk(steps=[ChunkAction(control='space', duration_ms=100)])
    p45_drive = Drive(
        view='pan', keys=['a'], chunk=FINITE_STRIKE, chunk_requires_unchanged=True,
    )
    ep.short.publish(45, None, guard=GUARD, on_loss=on_loss_dodge, captured_ms=208769)
    writer.pending = (45, p45_drive)
    writer.pending_source = (11372, True)
    writer.pending_observed_ms = 208769
    _push(writer, 211.009, gen=45, seq=11500)

    # Stale state-dependent chunk is skipped (0 mouse_left presses), while keys, guard, and on_loss stay active!
    assert ('mouse_left', True) not in edges
    assert ('a', True) in edges
    assert ep.short.guard == GUARD
    assert ep.short.on_loss == on_loss_dodge

    # Skip does not stall awaiting_feedback_frame waiting for the skipped chunk's duration.
    assert writer.awaiting_feedback_frame(211.050) is False

    snap = writer.review_snapshot(211.050)
    wait = snap['chunk_waits'][-1]
    assert wait['policy'] == 45
    assert wait['state'] == 'skipped_state_changed'
    assert wait['reason'] == 'damage'
    assert wait['source_frame'] == 11372
    assert wait['onset_frame'] == 11452
    assert wait['confirmed_frame'] == 11453
    assert wait['confirmed_policy'] == 44
    assert wait['observed_ms'] == 208769
    assert wait['onset_ms'] == 210102
    assert wait['confirmed_ms'] == 210253
    assert wait['activated_ms'] == 211009
    assert wait['presses'] == {}

    timing = snap['policy_timing']
    assert timing['policy'] == 45
    assert timing['source_frame'] == 11372
    assert timing['observed_ms'] == 208769
    assert timing['activated_frame'] == 11500
    assert timing['activated_ms'] == 211009
    assert timing['observed_to_activated_ms'] == 2240
    assert timing['first_press_ms'] == 211009
    assert timing['first_press_control'] == 'a'
    assert timing['first_press_origin'] == 'keys'
    assert 'first_chunk_press_ms' not in timing
    assert timing['chunk_outcome'] == 'skipped_state_changed'
    assert timing['changed_before_activation'] is True
    assert timing['confirmed_changes'][0]['phase'] == 'before_activation'
    assert timing['confirmed_changes'][0]['policy'] == 44

    # DispatchReceipt & local_timing also preserve the exact timing ledger.
    receipt_report = ep.short.receipts[45].report()
    assert receipt_report['dispatch']['timing']['chunk_outcome'] == 'skipped_state_changed'
    assert receipt_report['dispatch']['timing']['observed_ms'] == 208769
    lt = local_timing(writer.stats())
    assert lt['chunk_waits'][-1]['state'] == 'skipped_state_changed'
    assert lt['policy_timings'][-1]['policy'] == 45


def test_undeclared_dependency_is_not_cancelled_and_reports_exact_causal_timing():
    """Without chunk_requires_unchanged, nothing is stopped; exact timing separates prior reflex vs chunk."""
    writer, edges, ep, engine = _setup_writer()
    writer.origin = 0.0
    cues = [dict(c, hold_ms=300) for c in RULES]
    ep.short.publish(44, None, guard=GUARD, captured_ms=206000)
    writer.pending = (44, Drive(view='pan', keys=[], cues=cues))
    writer.pending_source = (11200, True)
    writer.pending_observed_ms = 206000
    _push(writer, 206.500, gen=44, seq=11250)

    # Confirmed hit during P44 after P45's source frame.
    loss = Loss(frame=11452, at_ms=210102, confirmed_ms=210253, before=0.725, after=0.4625)
    with engine.condition:
        ep._on_confirmed_loss(loss, _sig(11453, 210.253, 44), 44, writer, engine)

    # Prior policy 44 triggers a local cue reflex right before P45 activates.
    from src.computer_use.realtime.color_cues import CueEdge
    _push(writer, 210.900, gen=44, seq=11495, cue_edges=(CueEdge(0),))
    assert ('a', True) in edges

    # P45 does NOT declare chunk_requires_unchanged -> must NOT stop its chunk; waits behind P44's cue then presses.
    ep.short.publish(45, None, guard=GUARD, captured_ms=208769)
    writer.pending = (45, Drive(view='pan', keys=[], cues=cues, chunk=FINITE_STRIKE))
    writer.pending_source = (11372, True)
    writer.pending_observed_ms = 208769
    _push(writer, 211.009, gen=45, seq=11500)
    assert ('mouse_left', True) not in edges  # still waiting behind P44 cue reflex

    # P44 reflex finishes at 211.200 -> P45 chunk presses at 211.250.
    _push(writer, 211.250, gen=45, seq=11520)
    assert ('mouse_left', True) in edges

    timing = writer.review_snapshot(211.300)['policy_timing']
    assert timing['policy'] == 45
    assert timing['source_frame'] == 11372
    assert timing['observed_ms'] == 208769
    assert timing['activated_ms'] == 211009
    assert timing['first_press_ms'] == 211250
    assert timing['first_press_control'] == 'mouse_left'
    assert timing['first_chunk_press_ms'] == 211250
    assert timing['observed_to_chunk_press_ms'] == 2481
    assert timing['activated_to_chunk_press_ms'] == 241
    assert timing['changed_before_activation'] is True
    assert timing['changed_before_first_press'] is True
    assert timing['changed_before_chunk_press'] is True
    assert timing['confirmed_changes'][0]['confirmed_ms'] == 210253
    assert timing['confirmed_changes'][0]['policy'] == 44


def test_post_activation_unstarted_chunk_waiting_or_delayed_skips_but_started_chunk_continues():
    # 1) Waiting behind active reflex -> confirmed hit before admission drops chunk.
    writer, edges, ep, engine = _setup_writer()
    writer.origin = 0.0
    cues = [dict(c, hold_ms=400) for c in RULES]
    ep.short.publish(1, None, guard=GUARD, captured_ms=100)
    writer.pending = (1, Drive(view='pan', keys=[], cues=cues))
    writer.pending_source = (10, True)
    _push(writer, 0.20, gen=1, seq=20)
    from src.computer_use.realtime.color_cues import CueEdge
    _push(writer, 0.25, gen=1, seq=25, cue_edges=(CueEdge(0),))

    ep.short.publish(2, None, guard=GUARD, captured_ms=220)
    writer.pending = (2, Drive(view='pan', keys=[], cues=cues, chunk=FINITE_STRIKE, chunk_requires_unchanged=True))
    writer.pending_source = (22, True)
    writer.pending_observed_ms = 220
    _push(writer, 0.30, gen=2, seq=30)
    assert writer.chunks.base is not None and not writer.chunks.base.admitted

    # Hit confirmed while chunk is still waiting unstarted behind cue reflex.
    with engine.condition:
        ep._on_confirmed_loss(Loss(34, 340, 350, 0.9, 0.7), _sig(35, 0.35, 2), 2, writer, engine)
    _push(writer, 0.70, gen=2, seq=70)
    assert ('mouse_left', True) not in edges
    assert writer.review_snapshot(0.72)['chunk_waits'][-1]['state'] == 'skipped_state_changed'

    # 2) Admitted with at_ms=300 (zero presses yet) -> confirmed hit at t=150 drops it before first press; on_loss still runs!
    writer2, edges2, ep2, engine2 = _setup_writer()
    writer2.origin = 0.0
    on_loss_roll = ActionChunk(steps=[ChunkAction(control='space', duration_ms=100)])
    ep2.short.publish(1, None, guard=GUARD, on_loss=on_loss_roll, captured_ms=1000)
    writer2.pending = (1, Drive(view='pan', keys=['w'], chunk=DELAYED_STRIKE, chunk_requires_unchanged=True))
    writer2.pending_source = (100, True)
    writer2.pending_observed_ms = 1000
    _push(writer2, 1.05, gen=1, seq=105)
    assert ('w', True) in edges2 and ('mouse_left', True) not in edges2

    loss = Loss(112, 1120, 1150, 0.9, 0.7)
    with engine2.condition:
        ep2._on_confirmed_loss(loss, _sig(115, 1.15, 1), 1, writer2, engine2)
        ep2.short.confirm_loss(115, 1, 1.15, writer2.control_epoch, sample_ms=1150)
    _push(writer2, 1.16, gen=1, seq=116)
    assert ('space', True) in edges2  # on_loss fires cleanly!
    _push(writer2, 1.40, gen=1, seq=140)
    assert ('mouse_left', True) not in edges2  # delayed unstarted chunk never pressed!
    assert writer2.review_snapshot(1.42)['policy_timing']['chunk_outcome'] == 'skipped_state_changed'

    # 3) Already started chunk (step 0 already pressed) is NOT cancelled mid-combo by a later hit!
    writer3, edges3, ep3, engine3 = _setup_writer()
    writer3.origin = 0.0
    ep3.short.publish(1, None, guard=GUARD, captured_ms=1000)
    writer3.pending = (1, Drive(view='pan', keys=[], chunk=TWO_STEP_STRIKE, chunk_requires_unchanged=True))
    writer3.pending_source = (100, True)
    writer3.pending_observed_ms = 1000
    _push(writer3, 1.05, gen=1, seq=105)
    assert ('mouse_left', True) in edges3  # step 0 already dispatched!

    with engine3.condition:
        ep3._on_confirmed_loss(Loss(108, 1080, 1100, 0.9, 0.7), _sig(110, 1.10, 1), 1, writer3, engine3)
    _push(writer3, 1.22, gen=1, seq=122)
    assert ('space', True) in edges3  # step 1 still completes!
    timing3 = writer3.review_snapshot(1.25)['policy_timing']
    assert timing3['chunk_outcome'] == 'started'
    assert timing3['confirmed_changes'][0]['phase'] == 'after_first_press'


@pytest.mark.parametrize(
    'onset_frame, confirmed_frame, should_skip',
    [
        (98, 99, False),   # strictly before capture
        (99, 100, False),  # confirmed on exact same frame as capture -> keep
        (100, 100, False), # onset and confirmed on exact same frame as capture -> keep
        (100, 101, True),  # confirmed strictly after capture -> skip
        (101, 102, True),  # strictly after capture -> skip
    ],
)
def test_same_frame_and_before_after_capture_boundaries(onset_frame: int, confirmed_frame: int, should_skip: bool):
    writer, edges, ep, engine = _setup_writer()
    writer.origin = 0.0
    ep.short.publish(1, None, guard=GUARD, captured_ms=500)
    writer.pending = (1, Drive(view='pan', keys=[]))
    writer.pending_source = (50, True)
    _push(writer, 0.60, gen=1, seq=60)

    loss = Loss(frame=onset_frame, at_ms=onset_frame * 10, confirmed_ms=confirmed_frame * 10, before=0.9, after=0.7)
    with engine.condition:
        ep._on_confirmed_loss(loss, _sig(confirmed_frame, confirmed_frame / 100, 1), 1, writer, engine)

    ep.short.publish(2, None, guard=GUARD, captured_ms=1000)
    writer.pending = (2, Drive(view='pan', keys=[], chunk=FINITE_STRIKE, chunk_requires_unchanged=True))
    writer.pending_source = (100, True)
    writer.pending_observed_ms = 1000
    _push(writer, 1.10, gen=2, seq=110)

    assert (('mouse_left', True) not in edges) is should_skip
    timing = writer.review_snapshot(1.12)['policy_timing']
    if should_skip:
        assert timing['chunk_outcome'] == 'skipped_state_changed'
        assert timing['confirmed_changes'][0]['frame'] == confirmed_frame
    else:
        assert timing['chunk_outcome'] == 'started'
        assert 'confirmed_changes' not in timing


def test_continuous_hits_no_starvation_gradual_drain_and_old_generation_boundaries():
    writer, edges, ep, engine = _setup_writer()
    writer.origin = 0.0
    ep.short.publish(1, None, guard=GUARD, captured_ms=100)
    writer.pending = (1, Drive(view='pan', keys=[]))
    writer.pending_source = (10, True)
    _push(writer, 0.20, gen=1, seq=20)

    # 1) Rapid consecutive hits while guard is armed never cancel in-flight review (no starvation).
    in_flight = writer.visual.review
    for idx, seq in enumerate((110, 120, 130, 140), 1):
        loss = Loss(frame=seq - 1, at_ms=(seq - 1) * 10, confirmed_ms=seq * 10, before=1.0 - 0.1 * idx, after=0.9 - 0.1 * idx)
        with engine.condition:
            ep._on_confirmed_loss(loss, _sig(seq, seq / 100, 1), 1, writer, engine)
    assert not in_flight.is_set()

    # Defense/recovery policy (without chunk_requires_unchanged) from source_frame=100 executes normally!
    recovery_chunk = ActionChunk(steps=[ChunkAction(control='space', duration_ms=100)])
    ep.short.publish(2, None, guard=GUARD, captured_ms=1000)
    writer.pending = (2, Drive(view='pan', keys=['s'], chunk=recovery_chunk, chunk_requires_unchanged=False))
    writer.pending_source = (100, True)
    writer.pending_observed_ms = 1000
    _push(writer, 1.50, gen=2, seq=150)
    assert ('s', True) in edges and ('space', True) in edges
    timing2 = writer.review_snapshot(1.52)['policy_timing']
    assert timing2['confirmed_change_count'] == 4
    assert timing2['changed_before_activation'] is True

    # 2) Fresh policy 3 from source_frame=160 (> 140) with delayed old-generation hit (frame=135, policy=1) still executes!
    edges.clear()
    ep.short.publish(3, None, guard=GUARD, captured_ms=1600)
    writer.pending = (3, Drive(view='pan', keys=[], chunk=DELAYED_STRIKE, chunk_requires_unchanged=True))
    writer.pending_source = (160, True)
    writer.pending_observed_ms = 1600
    _push(writer, 1.65, gen=3, seq=165)
    # Delayed old-generation loss (frame 135 <= source_frame 160) arrives while P3's delayed strike is unstarted.
    with engine.condition:
        ep._on_confirmed_loss(Loss(134, 1340, 1350, 0.6, 0.4), _sig(135, 1.35, 1), 1, writer, engine)
    # Gradual drain (decline_from is not None) on frame 170 also does NOT cancel the chunk.
    with engine.condition:
        ep._on_confirmed_loss(Loss(170, 1700, 1710, 0.5, 0.4, decline_from=162), _sig(171, 1.71, 3), 3, writer, engine)
    _push(writer, 2.00, gen=3, seq=200)
    assert ('mouse_left', True) in edges
    assert writer.review_snapshot(2.02)['policy_timing']['chunk_outcome'] == 'started'


def test_status_changed_and_prior_reflex_separation_in_non_learning_mode():
    writer, edges, _ = scheduler_fixture()
    writer.scope = NS(max_ms=None, area=Box(x=0, y=0, width=128, height=72), controls=CONTROLS)
    writer.origin = 0.0
    cues = [dict(c, hold_ms=250) for c in RULES]
    writer.pending = (1, Drive(view='pan', keys=[], cues=cues))
    writer.pending_source = (10, False)
    writer.pending_observed_ms = 100
    _push(writer, 0.20, gen=1, seq=20, status_revision=0)

    # Prior policy 1 reflex starts at t=0.25 with a two-step cue so its second press lands during policy 2.
    from src.computer_use.realtime.color_cues import CueEdge
    two_step_cues = [dict(RULES[0], hold_ms=80, follow_up=[dict(control='d', at_ms=150, duration_ms=80)])]
    writer.pending = (2, Drive(view='pan', keys=[], cues=two_step_cues))
    writer.pending_source = (22, False)
    writer.pending_observed_ms = 220
    _push(writer, 0.24, gen=2, seq=24, status_revision=0)
    _push(writer, 0.25, gen=2, seq=25, status_revision=0, cue_edges=(CueEdge(0),))

    # Policy 3 activates while Policy 2's cue follow-up ('d' at 0.40) is still pending;
    # status_changed fires at seq=35 -> skips P3's state-dependent chunk while P2's follow-up stays separate!
    writer.pending = (3, Drive(view='pan', keys=[], cues=two_step_cues, chunk=FINITE_STRIKE, chunk_requires_unchanged=True))
    writer.pending_source = (26, False)
    writer.pending_observed_ms = 260
    _push(writer, 0.35, gen=3, seq=35, status_revision=1)
    _push(writer, 0.42, gen=3, seq=42, status_revision=1)

    assert ('mouse_left', True) not in edges
    assert ('d', True) in edges  # P2's local cue follow-up still completed!
    timing3 = writer.review_snapshot(0.45)['policy_timing']
    assert timing3['chunk_outcome'] == 'skipped_state_changed'
    assert timing3['skipped_chunk']['kind'] == 'status_changed'
    assert timing3['prior_reflex_presses'] == {'d': 1}
    assert 'first_press_ms' not in timing3


def test_end_to_end_live_plan_late_decision_with_confirmed_loss_during_inference():
    """Real LivePlan._review + Attempt + Episode.observe + DriveScheduler end-to-end verification."""
    writer, edges, engine, detector, view, _ = _live_harness(CONTROLS, lambda gen, patch: None)
    detector.viewport = detector.prompt_viewport = lambda img: img
    engine.token = NS(trigger=lambda *_: None)
    attempt = _make_attempt(STANDARD, CONTROLS, GUARD)
    ep = attempt.episode = Episode((320, 160), make_meter(), (), frozenset(), CONTROLS)
    writer.short = ep.short
    ep.short.standby_guard = GUARD

    def prompt(frame, *a, **kw):
        attempt.last_view_ms = round((frame.captured - writer.origin) * 1000)
        return '', {}

    attempt.prompt = prompt
    attempt.resolve = lambda d, drv, *a, **kw: (drv, None)

    review2_started, release_review2 = Event(), Event()
    prompts: list[str] = []

    def decide_live(*, prompt_text, **kw):
        prompts.append(prompt_text)
        n = len(prompts)
        if n == 1:
            return Decision(
                kind='drive', summary='initial guard', guard=GUARD,
                drive=Drive(view='pan', keys=[], review_ms=10),
            )
        if n == 2:
            review2_started.set()
            assert release_review2.wait(timeout=4.0)
            return Decision(
                kind='drive', summary='situational strike with sidestep', guard=GUARD,
                drive=Drive(
                    view='pan', keys=['a'], chunk=FINITE_STRIKE,
                    chunk_requires_unchanged=True, review_ms=10,
                ),
            )
        return Decision(kind='blocked', summary='observed timing feedback')

    plan = LivePlan(view, NS(decide_live=decide_live), 'fight', [], budget=5, trace=[], hud=None)
    plan.attempt = attempt
    start = perf_counter() + 0.02

    def push_sample(seq: int, level: float, *, wait: bool = True):
        t = start + (seq - 100) * 0.05
        img = meter_frame(level)
        with engine.condition:
            writer.clock = lambda: t
            sig = _sig(seq, t, detector.generation)
            engine.latest_frame = Frame(seq=seq, captured=t, arrived=t, pixels=img)
            engine.signal = sig
            writer.tick(sig, 1, Tuning(), lambda: False)
            engine.condition.notify_all()
        if wait:
            deadline = perf_counter() + 3.0
            while perf_counter() < deadline:
                with engine.condition:
                    if ep.latest is not None and ep.latest.sample.frame >= seq:
                        return
                Event().wait(0.002)
            raise AssertionError(f'Episode.observe stalled at {seq}')

    ep_worker = Thread(target=ep.observe, args=(engine, detector), daemon=True)
    rev_worker = Thread(target=plan._worker, args=(engine, detector), daemon=True)
    ep_worker.start()
    rev_worker.start()
    try:
        # Establish baseline high HP (0.8) and activate P1 with guard armed, then start P2 review.
        seq = 100
        for _ in range(12):
            push_sample(seq, 0.8)
            seq += 1
            if review2_started.is_set() and len(ep.frames) >= 2:
                break
        assert review2_started.is_set()
        assert ep.short.guard == GUARD

        # While P2 is in-flight, player takes a confirmed HP drop (0.8 -> 0.5) on continuous frames.
        review_before = writer.visual.review
        for _ in range(8):
            push_sample(seq, 0.5)
            seq += 1
            if ep.losses:
                break
        assert ep.losses and not review_before.is_set()

        # Release late P2 decision; drive frames until P2 activates and P3 observes the timing feedback.
        release_review2.set()
        deadline = perf_counter() + 4.0
        while rev_worker.is_alive() and perf_counter() < deadline:
            push_sample(seq, 0.5, wait=False)
            seq += 1
            Event().wait(0.005)
        assert not rev_worker.is_alive()
        assert plan.status == 'blocked'
        assert ('a', True) in edges
        assert ('mouse_left', True) not in edges
        assert len(prompts) == 3
        assert '"policy_timing":' in prompts[2]
        assert '"skipped_state_changed"' in prompts[2]
        assert '"changed_before_activation":true' in prompts[2]
    finally:
        release_review2.set()
        engine.cancel.set()
        with engine.condition:
            engine.condition.notify_all()
        rev_worker.join(2.0)
        ep_worker.join(2.0)
        assert not rev_worker.is_alive() and not ep_worker.is_alive()


def test_awaiting_feedback_frame_distinguishes_unskipped_initial_generation_from_skipped_generation():
    """Unactivated generation=0 with no skip must still wait for review_delay_ms; only a real skipped gen wakes early."""
    chunk_380 = ActionChunk(steps=[ChunkAction(control='mouse_left', at_ms=380, duration_ms=90)])

    # 1) Initial unactivated scheduler (generation=0, no skip recorded -> _chunk_skipped_gen is None): waits for 730ms.
    writer0, edges0, _ = scheduler_fixture()
    writer0._policy_started_at = 1.0
    writer0.drive = Drive(view='pan', keys=[], chunk=chunk_380)
    assert writer0.generation == 0 and writer0._chunk_skipped_gen is None
    assert writer0.drive.review_delay_ms == 730
    assert writer0.awaiting_feedback_frame(1.38) is True
    assert writer0.awaiting_feedback_frame(1.74) is False
    assert not edges0

    # 2) Activated gen 1 with no skip: still waits for 730ms.
    writer1, edges1, tick1 = scheduler_fixture()
    writer1.pending = (1, Drive(view='pan', keys=[], chunk=chunk_380))
    writer1.pending_source = (900, True)
    tick1(1.0)
    assert writer1.generation == 1 and writer1._chunk_skipped_gen is None
    assert writer1.awaiting_feedback_frame(writer1.policy_started_at + 0.38) is True
    assert writer1.awaiting_feedback_frame(writer1.policy_started_at + 0.74) is False
    assert not edges1

    # 3) Activated gen 1 where chunk_requires_unchanged=True IS skipped: wakes early when review_ms is omitted.
    writer_skip, edges_skip, tick_skip = scheduler_fixture()
    writer_skip.note_confirmed_state_change(
        ConfirmedStateChange(kind='damage', frame=950, policy=0, onset_frame=945, confirmed_ms=950)
    )
    writer_skip.pending = (1, Drive(view='pan', keys=[], chunk=chunk_380, chunk_requires_unchanged=True))
    writer_skip.pending_source = (900, True)
    tick_skip(1.0)
    assert writer_skip.generation == 1 and writer_skip._chunk_skipped_gen == 1
    assert writer_skip.awaiting_feedback_frame(writer_skip.policy_started_at + 0.38) is False
    assert writer_skip.awaiting_feedback_frame(writer_skip.policy_started_at + 0.74) is False
    assert not edges_skip

    # 4) Activated gen 1 skipped WITH explicit review_ms=730: explicit wait is preserved.
    writer_exp, edges_exp, tick_exp = scheduler_fixture()
    writer_exp.note_confirmed_state_change(
        ConfirmedStateChange(kind='damage', frame=950, policy=0, onset_frame=945, confirmed_ms=950)
    )
    writer_exp.pending = (
        1, Drive(view='pan', keys=[], chunk=chunk_380, chunk_requires_unchanged=True, review_ms=730),
    )
    writer_exp.pending_source = (900, True)
    tick_exp(1.0)
    assert writer_exp.generation == 1 and writer_exp._chunk_skipped_gen == 1
    assert writer_exp.awaiting_feedback_frame(writer_exp.policy_started_at + 0.38) is True
    assert writer_exp.awaiting_feedback_frame(writer_exp.policy_started_at + 0.74) is False
    assert not edges_exp

    # 5) Switching to fresh gen 2 after gen 1 skipped: gen 1 skip does not bypass gen 2 feedback wait.
    writer_skip.pending = (2, Drive(view='pan', keys=[], chunk=chunk_380, chunk_requires_unchanged=True))
    writer_skip.pending_source = (1001, True)
    tick_skip(1.1, generation=2)
    assert writer_skip.generation == 2 and writer_skip._chunk_skipped_gen == 1
    assert writer_skip.awaiting_feedback_frame(writer_skip.policy_started_at + 0.38) is True
    assert writer_skip.awaiting_feedback_frame(writer_skip.policy_started_at + 0.74) is False
    assert not edges_skip
