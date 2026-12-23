"""Regression tests for stillness handling after finite pure-directional chunks."""
from __future__ import annotations

from types import SimpleNamespace as NS

import numpy as np
import pytest

from src.computer_use.realtime.action_space import ActionChunk, ChunkAction
from src.computer_use.realtime.camera_servo import CombatTelemetryAnalyzer
from src.computer_use.realtime.directions import Directions, STANDARD
from src.computer_use.realtime.drive import Drive, DriveMatch
from src.computer_use.realtime.interception import Intercept
from src.computer_use.realtime.move_clock import GuardPlan
from src.computer_use.realtime.policy import Box, Signal, Tuning
from src.computer_use.realtime.short_horizon import ShortHorizon
from tests.test_computer_use_cooperation import shared_writer
from tests.test_computer_use_live_cadence import REGION, RULES, scheduler_fixture


IJKL = Directions('i', 'k', 'j', 'l')


def _setup_writer(directions: Directions, extra_controls=()):
    writer, edges, _ = scheduler_fixture()
    writer.directions = directions
    writer.feedback.movement = writer.reactions.movement = directions.keys
    writer.scope.controls = sorted(
        set(directions.keys) | {'w', 'a', 's', 'd', 'mouse_left', 'mouse_right', 'shift', 'move_relative'}
        | set(extra_controls)
    )
    return writer, edges


def _push(writer, ts: float, *, generation: int = 1, stuck: bool = False, delay: float = 0.0,
          seq: int | None = None, sector_flow_px=None):
    now = ts + delay
    writer.clock = writer.feedback.clock = lambda: now
    match = DriveMatch(
        score=1.0, x=0, y=0, scale=1.0, anchor_score=1.0, generation=generation,
        offset=None, stuck=stuck, sector_flow_px=sector_flow_px,
    )
    signal = Signal(
        revision=1, seq=round(ts * 1000) if seq is None else seq,
        captured=ts, arrived=now, since=1.0, streak=2, match=match, controls=(),
    )
    writer.tick(signal, 1, Tuning(), lambda: False)
    return signal


@pytest.mark.parametrize('directions', [STANDARD, IJKL], ids=['default_wasd', 'remapped_ijkl'])
def test_expired_pure_directional_chunk_restores_stillness_and_keeps_unblocked_motion_continuous(directions):
    """After a finite pure-directional chunk finishes, stillness stops/releases/wakes while unstuck motion stays held."""
    fwd, right = directions.forward, directions.right
    short_chunk = ActionChunk(steps=[ChunkAction(control=right, duration_ms=100)])
    drive = Drive.model_validate(
        dict(view='pan', keys=[right, fwd], travel=True, chunk=short_chunk),
        context={'directions': directions},
    )

    # 1) Real CombatTelemetryAnalyzer on synthetic static frames -> stuck fires after chunk expires.
    rng = np.random.default_rng(198)
    static_frame = rng.integers(0, 256, (108, 192, 3), dtype=np.uint8)
    t_ana = [1.0]
    analyzer = CombatTelemetryAnalyzer(clock=lambda: t_ana[0], stuck_detection=True)

    writer, edges = _setup_writer(directions)
    writer.pending = (109, drive)
    recorded_motion = []
    writer.detector = NS(
        panorama=NS(estimate=None),
        record_motion=lambda direction, turning, now: recorded_motion.append((frozenset(direction), turning, now)),
    )

    review_before = None
    for idx in range(10):
        ts = 1.0 + idx * 0.12
        t_ana[0] = ts
        obs = analyzer.observe_frame(static_frame, moving=True)
        _push(writer, ts, generation=109, stuck=bool(obs.stuck), sector_flow_px=obs.sector_flow_px)
        if idx == 0:
            assert writer.chunks.base is not None
            assert writer.down == {right, fwd}
            assert writer.policy_combat is False
            review_before = writer.visual.review
        elif idx == 1:
            # Chunk finished (120ms >= 100ms), base cleared, travel keys remain held continuously without extra edges.
            assert writer.chunks.base is None
            assert writer.down == {right, fwd}
            assert edges == [(right, True), (fwd, True)]
            assert recorded_motion[-1][0] == frozenset({right, fwd})

    assert writer.travel.stops == 1 and writer.down == set()
    assert writer.state_snapshot()['travel'] == 'stopped_on_stillness'
    assert review_before.is_set() and writer.visual.urgent is True
    last_ev = writer.visual.history[-1]
    assert last_ev['kind'] == 'stillness' and last_ev['effect'] == 'stopped_on_stillness' and last_ev['refresh_review'] is True
    assert edges == [(right, True), (fwd, True), (min(right, fwd), False), (max(right, fwd), False)]

    # 2) No-stillness control (stuck=False): movement remains genuinely continuous after short chunk ends.
    writer_ok, edges_ok = _setup_writer(directions)
    writer_ok.pending = (109, drive)
    for idx in range(10):
        _push(writer_ok, 1.0 + idx * 0.12, generation=109, stuck=False)
        if idx >= 1:
            assert writer_ok.chunks.base is None and writer_ok.down == {right, fwd}
            assert writer_ok.travel.held_since == pytest.approx(1.0)
            assert writer_ok.travel.held_keys == tuple(sorted((right, fwd)))
    assert writer_ok.travel.stops == 0 and edges_ok == [(right, True), (fwd, True)]


@pytest.mark.parametrize('directions', [STANDARD, IJKL], ids=['default_wasd', 'remapped_ijkl'])
def test_expired_pure_directional_chunk_restores_authorized_stillness_detour_turn_and_resume(directions):
    """After a finite pure-directional chunk ends, on_stillness detour, stillness_yaw, and stillness_resume run cleanly."""
    fwd, right, left = directions.forward, directions.right, directions.left
    writer, edges = _setup_writer(directions)
    turns = []
    writer.device.relative = lambda dx, dy: turns.append((dx, dy))
    drive = Drive.model_validate(
        dict(
            view='pan', keys=[right, fwd], travel=True,
            chunk=dict(steps=[dict(control=right, duration_ms=100)]),
            on_stillness=dict(steps=[dict(control=left, duration_ms=300)]),
            stillness_yaw=1200,
            stillness_resume=True,
        ),
        context={'directions': directions},
    )
    writer.pending = (1, drive)
    _push(writer, 1.00)
    assert writer.chunks.base is not None and writer.down == {right, fwd}

    _push(writer, 1.15)
    assert writer.chunks.base is None and writer.down == {right, fwd}
    pre_review = writer.visual.review

    # Stall after 450ms -> invalidates pre-stillness review, releases travel keys, starts detour + stillness_yaw.
    _push(writer, 1.60, stuck=True)
    assert pre_review.is_set() and writer.visual.superseded_by == 'stillness'
    assert writer.travel.stops == 1 and writer.down == {left}
    assert writer.chunks.reflex is not None and writer.chunks.reflex.reason == 'stillness'
    assert writer.awaiting_feedback_frame(1.75) is True

    # Mid-detour: detour stays active, camera turns, stillness wait is not prematurely cleared.
    _push(writer, 1.75, stuck=False)
    assert writer.down == {left} and writer.awaiting_feedback_frame(1.75) is True
    assert any(dx > 0 for dx, _ in turns)

    # Post-detour (>= 1.60 + 0.45): travel resumes once and fresh frame wakes VLM cleanly.
    _push(writer, 2.06, stuck=False)
    assert writer.travel.resumed is True and writer.down == {right, fwd}
    assert writer.visual.urgent is True and writer.awaiting_feedback_frame(2.06) is False
    assert writer.visual.history[-1]['effect'] == 'stillness_response'


def test_active_delayed_multibeat_waiting_and_repeating_chunks_remain_protected():
    """Ongoing, delayed, multi-beat-gap, waiting-admission, and repeating chunks must never be interrupted by stillness."""
    # 1) Active long directional chunk (duration_ms=3000): protected while active, stops only after it ends.
    w_long, _ = _setup_writer(STANDARD)
    w_long.pending = (1, Drive(
        view='pan', keys=['d', 'w'], travel=True,
        chunk=ActionChunk(steps=[ChunkAction(control='d', duration_ms=3000)]),
    ))
    _push(w_long, 1.00)
    _push(w_long, 2.50, stuck=True)
    assert w_long.chunks.base is not None and w_long.travel.stops == 0 and w_long.down == {'d', 'w'}
    _push(w_long, 4.10, stuck=True)
    assert w_long.chunks.base is None and w_long.travel.stops == 1 and w_long.down == set()

    # 2) Delayed start directional chunk (at_ms=800, duration_ms=100): protected before start even when chunk_controls empty.
    w_delay, _ = _setup_writer(STANDARD)
    w_delay.pending = (1, Drive(
        view='pan', keys=['d', 'w'], travel=True,
        chunk=ActionChunk(steps=[ChunkAction(control='d', at_ms=800, duration_ms=100)]),
    ))
    _push(w_delay, 1.00)
    _push(w_delay, 1.60, stuck=True)
    assert w_delay.chunks.base is not None and w_delay.travel.stops == 0 and w_delay.down == {'d', 'w'}
    _push(w_delay, 1.95, stuck=True)
    assert w_delay.chunks.base is None and w_delay.travel.stops == 1 and w_delay.down == set()

    # 3) Multi-beat gap (beat 1: 0..100ms, beat 2: 700..800ms): protected during silent gap at 1.60, stops after 1.80.
    w_gap, _ = _setup_writer(STANDARD)
    w_gap.pending = (1, Drive(
        view='pan', keys=['d', 'w'], travel=True,
        chunk=ActionChunk(steps=[ChunkAction(control='d', at_ms=0, duration_ms=100, count=2, every_ms=700)]),
    ))
    _push(w_gap, 1.00)
    _push(w_gap, 1.60, stuck=True)
    assert w_gap.chunks.base is not None and w_gap.travel.stops == 0 and w_gap.down == {'d', 'w'}
    _push(w_gap, 1.85, stuck=True)
    assert w_gap.chunks.base is None and w_gap.travel.stops == 1 and w_gap.down == set()

    # 4) Waiting-for-admission directional chunk behind an active reflex stays protected until admitted and finished.
    w_wait, _ = _setup_writer(STANDARD)
    w_wait.chunks.trigger_reflex(ActionChunk(steps=[ChunkAction(control='a', duration_ms=500)]), 'confirmed_loss', 1.00, cooldown_ms=0)
    w_wait.pending = (1, Drive(
        view='pan', keys=['d', 'w'], travel=True,
        chunk=ActionChunk(steps=[ChunkAction(control='d', duration_ms=200)]),
    ))
    _push(w_wait, 1.00)
    assert w_wait.chunks.base is not None and w_wait.chunks.base.admitted is False
    _push(w_wait, 1.40, stuck=True)
    assert w_wait.travel.stops == 0
    _push(w_wait, 1.55, stuck=True)  # Reflex ended; base just admitted at 1.55 (runs until 1.75).
    assert w_wait.chunks.base is not None and w_wait.chunks.base.admitted is True and w_wait.travel.stops == 0

    # 5) Repeating pure-directional chunk stays protected forever.
    w_rep, _ = _setup_writer(STANDARD)
    w_rep.pending = (1, Drive(
        view='pan', keys=['d', 'w'], travel=True,
        chunk=ActionChunk(steps=[ChunkAction(control='d', duration_ms=100)], repeat=True),
    ))
    _push(w_rep, 1.00)
    _push(w_rep, 2.50, stuck=True)
    assert w_rep.chunks.base is not None and w_rep.travel.stops == 0 and {'d', 'w'} <= w_rep.down


def test_nondirectional_mixed_and_unmatched_key_chunks_remain_protected_after_completion():
    """Non-directional, mixed, unlearned-direction, and non-remapped-key chunks never drop combat protection."""
    # 1) Finite non-directional chunk (mouse_left) stays protected even after base clears.
    w_atk, _ = _setup_writer(STANDARD)
    w_atk.pending = (1, Drive(
        view='pan', keys=['d', 'w'], travel=True,
        chunk=ActionChunk(steps=[ChunkAction(control='mouse_left', duration_ms=100)], repeat=False),
    ))
    _push(w_atk, 1.00)
    _push(w_atk, 1.20)
    assert w_atk.chunks.base is None and w_atk.policy_combat is False
    _push(w_atk, 1.65, stuck=True)
    assert w_atk.travel.stops == 0 and w_atk.down == {'d', 'w'}

    # 2) Finite mixed chunk (direction + shift) stays protected even after base clears.
    w_mix, _ = _setup_writer(STANDARD)
    w_mix.pending = (1, Drive(
        view='pan', keys=['d', 'w'], travel=True,
        chunk=ActionChunk(steps=[
            ChunkAction(control='d', duration_ms=100),
            ChunkAction(control='shift', duration_ms=100),
        ]),
    ))
    _push(w_mix, 1.00)
    _push(w_mix, 1.20)
    assert w_mix.chunks.base is None
    _push(w_mix, 1.65, stuck=True)
    assert w_mix.travel.stops == 0 and w_mix.down == {'d', 'w'}

    # 3) No hardcoded WASD: under remapped IJKL, a finished 'd' chunk is non-directional and stays protected.
    w_remap, _ = _setup_writer(IJKL)
    w_remap.pending = (1, Drive.model_validate(
        dict(view='pan', keys=['l', 'i'], travel=True, chunk=dict(steps=[dict(control='d', duration_ms=100)])),
        context={'directions': IJKL},
    ))
    _push(w_remap, 1.00)
    _push(w_remap, 1.20)
    assert w_remap.chunks.base is None
    _push(w_remap, 1.65, stuck=True)
    assert w_remap.travel.stops == 0 and w_remap.down == {'i', 'l'}

    # 4) Unlearned empty directions: a finished 'd' chunk cannot be assumed directional and stays protected.
    w_empty, _ = _setup_writer(Directions())
    w_empty.pending = (1, Drive(
        view='pan', keys=['d', 'w'], travel=True,
        chunk=ActionChunk(steps=[ChunkAction(control='d', duration_ms=100)]),
    ))
    _push(w_empty, 1.00)
    _push(w_empty, 1.20)
    assert w_empty.chunks.base is None
    _push(w_empty, 1.65, stuck=True)
    assert w_empty.travel.stops == 0 and w_empty.down == {'d', 'w'}


def test_combat_defense_measuring_and_reflex_protections_remain_intact_after_directional_chunk():
    """Explicit combat, guard, measuring, cues/gauge, intercept, and reflexes still block stillness after chunk ends."""
    pure_chunk = ActionChunk(steps=[ChunkAction(control='d', duration_ms=100)])

    # 1) Explicit policy_combat=True (pending_source flag).
    w_pc, _ = _setup_writer(STANDARD)
    w_pc.pending = (1, Drive(view='pan', keys=['d', 'w'], travel=True, chunk=pure_chunk))
    w_pc.pending_source = (100, True)
    _push(w_pc, 1.00)
    _push(w_pc, 1.65, stuck=True)
    assert w_pc.chunks.base is None and w_pc.policy_combat is True and w_pc.travel.stops == 0

    # 2) Explicit cues or on_gauge or button alongside pure-directional chunk.
    for extra in (
        dict(cues=[dict(RULES[0], hold_ms=150)]),
        dict(on_gauge=dict(region=REGION, action=dict(steps=[dict(control='mouse_left', duration_ms=100)], repeat=True))),
        dict(button='mouse_left'),
    ):
        w_ex, _ = _setup_writer(STANDARD)
        w_ex.pending = (1, Drive(view='pan', keys=['d', 'w'], travel=True, chunk=pure_chunk, **extra))
        _push(w_ex, 1.00)
        _push(w_ex, 1.65, stuck=True)
        assert w_ex.chunks.base is None and w_ex.travel.stops == 0

    # 3) Measured chunk (writer.measured_chunk == writer.generation) and gauge_fired.
    w_meas, _ = _setup_writer(STANDARD)
    w_meas.measured_chunk = 1
    w_meas.pending = (1, Drive(view='pan', keys=['d', 'w'], travel=True, chunk=pure_chunk))
    _push(w_meas, 1.00)
    _push(w_meas, 1.65, stuck=True)
    assert w_meas.chunks.base is None and w_meas.travel.stops == 0

    w_gf, _ = _setup_writer(STANDARD)
    w_gf.pending = (1, Drive(view='pan', keys=['d', 'w'], travel=True, chunk=pure_chunk))
    _push(w_gf, 1.00)
    w_gf.reactions.gauge_fired = True
    _push(w_gf, 1.65, stuck=True)
    assert w_gf.chunks.base is None and w_gf.travel.stops == 0

    # 4) ShortHorizon guard, combat_active, on_loss, or intercept armed on current generation.
    for setup_short in (
        lambda s: s.publish(1, None, guard=GuardPlan(control='mouse_right', hold_ms=180, earliest_ms=220, latest_ms=60)),
        lambda s: s.publish(1, None, combat_active=True),
        lambda s: s.publish(1, None, on_loss=ActionChunk(steps=[ChunkAction(control='mouse_right', duration_ms=120)])),
        lambda s: s.publish(
            1, None,
            intercept=Intercept(x=0.5, y=0.5, radius=0.1, response=ActionChunk(steps=[ChunkAction(control='mouse_right', duration_ms=120)])),
        ),
    ):
        w_sh, _ = _setup_writer(STANDARD)
        w_sh.short = ShortHorizon(frozenset(), w_sh.scope.controls, lambda *a: None)
        w_sh.short.directions = STANDARD
        setup_short(w_sh.short)
        w_sh.pending = (1, Drive(view='pan', keys=['d', 'w'], travel=True, chunk=pure_chunk))
        _push(w_sh, 1.00)
        _push(w_sh, 1.65, stuck=True)
        assert w_sh.chunks.base is None and w_sh.travel.stops == 0

    # 5) Active non-stillness reflex blocks stillness after pure-directional chunk finishes.
    w_ref, _ = _setup_writer(STANDARD)
    w_ref.pending = (1, Drive(view='pan', keys=['d', 'w'], travel=True, chunk=pure_chunk))
    _push(w_ref, 1.00)
    _push(w_ref, 1.20)
    assert w_ref.chunks.base is None
    w_ref.chunks.trigger_reflex(ActionChunk(steps=[ChunkAction(control='mouse_right', duration_ms=500)]), 'timed_guard', 1.50, cooldown_ms=0)
    _push(w_ref, 1.65, stuck=True)
    assert w_ref.travel.stops == 0 and w_ref.chunks.reflex.reason == 'timed_guard'


def test_cooperation_stale_signals_and_timeline_constraints_preserved_after_directional_chunk():
    """Co-play ownership, stale generation/age rejection, turn_end_ms, keys_ms, and pending remain intact."""
    pure_chunk = ActionChunk(steps=[ChunkAction(control='d', duration_ms=100)])

    # 1) Cooperation: player owns 'd'; after chunk ends, stillness stops only 'w' and yields opposing on_stillness.
    w_coop, edges, _, player = shared_writer()
    w_coop.pending = (1, Drive(
        view='pan', keys=['d', 'w'], travel=True, chunk=pure_chunk,
        on_stillness=ActionChunk(steps=[ChunkAction(control='a', duration_ms=200)]),
    ))
    _push(w_coop, 1.00)
    assert w_coop.down == {'d', 'w'}
    player.add('d')
    _push(w_coop, 1.15)
    assert w_coop.chunks.base is None and w_coop.down == {'w'}
    assert ('d', False) not in edges
    _push(w_coop, 1.65, stuck=True)
    assert w_coop.travel.stops == 1 and w_coop.down == set()
    assert ('w', False) in edges and ('d', False) not in edges and ('a', True) not in edges
    assert w_coop.stats()['stillness_events'][0]['yielded'] == {'a': 'player_overlap'}

    # 2) Stale generation, stale capture age, turn_end_ms, and pending are respected after chunk ends.
    w_time, _ = _setup_writer(STANDARD)
    w_time.device.relative = lambda dx, dy: None
    w_time.pending = (1, Drive(
        view='pan', keys=['d', 'w'], travel=True, yaw=200, pan_ms=450, chunk=pure_chunk,
    ))
    _push(w_time, 1.00)
    _push(w_time, 1.20)
    assert w_time.chunks.base is None and w_time.travel.held_since == pytest.approx(1.00)
    # Before turn_end_ms (1.45) + STILLNESS_SECONDS (0.45) = 1.90 -> must NOT stop.
    _push(w_time, 1.65, stuck=True)
    assert w_time.travel.stops == 0
    # Stale generation and stale frame age (> LIVE_EDGE_MAX_AGE) after 1.90 -> must NOT stop.
    _push(w_time, 1.95, generation=0, stuck=True)
    _push(w_time, 1.96, generation=1, stuck=True, delay=0.25)
    assert w_time.travel.stops == 0
    # Pending next policy blocks stillness -> must NOT stop while pending.
    w_time.pending = (2, Drive(view='pan', keys=['w'], travel=True))
    _push(w_time, 1.98, generation=1, stuck=True)
    assert w_time.travel.stops == 0
    w_time.pending = None
    # Fresh valid signal after turn_end_ms + STILLNESS_SECONDS -> stops cleanly!
    _push(w_time, 2.00, generation=1, stuck=True)
    assert w_time.travel.stops == 1 and w_time.down == set()

    # 3) Expired keys_ms does not emit stillness after release.
    w_exp, _ = _setup_writer(STANDARD)
    w_exp.pending = (1, Drive(
        view='pan', keys=['d', 'w'], travel=True, keys_ms=400, chunk=pure_chunk,
    ))
    _push(w_exp, 1.00)
    _push(w_exp, 1.45, stuck=True)
    assert w_exp.down == set() and w_exp.travel.stops == 0
