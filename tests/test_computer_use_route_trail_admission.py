"""Generic regression and counterexample tests for route trail recording and admission."""
from __future__ import annotations

from threading import Condition, Event, Thread
from types import SimpleNamespace as NS

import numpy as np
import pytest

from src.computer_use.fast_actor.learning.recording import Episode
from src.computer_use.fast_actor.learning.recording_types import Edge
from src.computer_use.fast_actor.route_memory import view_signature
from src.computer_use.fast_actor.route_trail import TrailMemory, TrailRecorder
from src.computer_use.realtime.capture import Frame
from src.computer_use.realtime.combat_observation import (
    CONTINUOUS_GAP_MS, LOSS_CONFIRM_FRAMES, LOSS_CONFIRM_MS, VISIBLE_CONFIRM_FRAMES, VISIBLE_CONFIRM_MS,
)
from src.computer_use.realtime.drive import DriveMatch
from src.computer_use.realtime.policy import Signal
from tests.test_computer_use_combat_observation import make_meter, meter_frame
from tests.test_computer_use_live_cadence import scheduler_fixture


def _distinct_frames(seed: int, count: int, *, shape: tuple[int, int, int] = (180, 320, 3)) -> list[np.ndarray]:
    rng = np.random.default_rng(seed)
    return [rng.integers(0, 256, size=shape, dtype=np.uint8) for _ in range(count)]


def _meter_scene(rng: np.random.Generator, level: float | None, *, obscured: bool = False) -> np.ndarray:
    """Distinct textured scene combined with the calibrated test meter strip."""
    bg = rng.integers(0, 256, size=(160, 320, 3), dtype=np.uint8)
    for _ in range(8):
        x0, y0 = int(rng.integers(0, 240)), int(rng.integers(0, 95))
        bg[y0:y0 + int(rng.integers(15, 50)), x0:x0 + int(rng.integers(20, 80))] = rng.integers(0, 256, size=3, dtype=np.uint8)
    hud = meter_frame(level, obscured=obscured, width=320, height=160)
    bg[110:145, 10:180] = hud[110:145, 10:180]
    return bg


class _FakePlayerTrace:
    def __init__(self, items):
        self._items = items

    def window(self, start_ms: int, end_ms: int, limit: int = 64) -> dict:
        actions, pointer = [], []
        for s_ms, e_ms, ctrl, dur, ptr in self._items:
            if s_ms >= start_ms and e_ms <= end_ms:
                if ctrl and dur > 0:
                    actions.append(dict(control=ctrl, duration_ms=dur))
                if ptr:
                    pointer.append(s_ms)
        return dict(actions=actions[:limit], pointer_motion_ms=pointer)


def test_delayed_confirmation_commits_boundary_excluding_combat_views_actions_camera_and_player():
    frames = _distinct_frames(101, 8)
    edges = (
        Edge(100, 1, 'nav_fwd', True, 0, 0), Edge(4500, 1, 'nav_fwd', False, 0, 0),
        # Post-boundary melee actions during delayed confirmation must never leak into the trail.
        Edge(5200, 2, 'guard_act', True, 0, 0), Edge(6000, 2, 'guard_act', False, 0, 0),
        Edge(6500, 2, 'dodge_act', True, 0, 0), Edge(7200, 2, 'dodge_act', False, 0, 0),
    )
    player = _FakePlayerTrace([(6100, 6900, 'player_combat', 500, True)])
    rec = TrailRecorder()

    assert rec.observe(frames[0], 0, edges, player, in_combat=False, resource_present=False, segment=1) is None
    assert rec.observe(frames[1], 2000, edges, player, in_combat=False, resource_present=False, segment=1) is None
    rec.observe_camera(-0.22)
    assert rec.observe(frames[2], 4000, edges, player, in_combat=False, resource_present=False, segment=1) is None
    rec.observe_camera(-0.18)
    # Candidate entry boundary at 4600ms (resource transitions False -> True); no commit yet.
    assert rec.observe(frames[3], 4600, edges, player, in_combat=False, resource_present=True, segment=1) is None
    assert rec.observe(frames[3], 4650, edges, player, in_combat=False, resource_present=True, segment=1) is None
    assert rec.observe(frames[3], 4710, edges, player, in_combat=False, resource_present=True, segment=1) is None
    # Combat frames, combat actions, combat camera turns, and discontinuity while awaiting independent confirmation.
    rec.observe_camera(0.60)
    assert rec.observe(frames[4], 6400, edges, player, in_combat=False, resource_present=True, segment=1) is None
    rec.on_discontinuity()
    rec.observe_camera(0.55)
    assert rec.observe(frames[5], 8400, edges, player, in_combat=False, resource_present=True, segment=2) is None
    assert rec.completed == []

    # Delayed independent confirmation arrives at 9500ms -> commits frozen boundary at 4600ms.
    trail = rec.observe(frames[6], 9500, edges, player, in_combat=True, resource_present=True, segment=2)
    assert trail is not None
    assert trail.destination == 'combat_encounter' and trail.source == 'agent'
    assert len(trail.steps) == 3
    all_keys = {k for s in trail.steps for k, _ in s.next_keys_ms}
    assert 'nav_fwd' in all_keys
    assert not (all_keys & {'guard_act', 'dodge_act', 'player_combat'})
    assert trail.steps[-1].turn_dir == 'right' and trail.steps[-1].pointer_turned is False
    mem = TrailMemory([trail])
    assert mem.lookup(view_signature(frames[4])) == []
    assert mem.lookup(view_signature(frames[5])) == []


def test_waiting_for_confirmation_preserves_full_max_steps_pre_entry_prefix():
    frames = _distinct_frames(112, TrailRecorder.MAX_STEPS + 6)
    edges = (Edge(0, 1, 'nav_fwd', True, 0, 0),)
    rec = TrailRecorder()

    t = 0
    for i in range(TrailRecorder.MAX_STEPS):
        assert rec.observe(frames[i], t, edges, None, in_combat=False, resource_present=False, segment=1) is None
        t += 1850
    # Candidate entry boundary after MAX_STEPS pre-entry breadcrumbs.
    boundary_t = t
    assert rec.observe(frames[TrailRecorder.MAX_STEPS], boundary_t, edges, None, in_combat=False, resource_present=True, segment=1) is None
    assert rec.observe(frames[TrailRecorder.MAX_STEPS], boundary_t + 50, edges, None, in_combat=False, resource_present=True, segment=1) is None
    assert rec.observe(frames[TrailRecorder.MAX_STEPS], boundary_t + 110, edges, None, in_combat=False, resource_present=True, segment=1) is None
    # Five combat intervals elapse before confirmation (evicting front of live _draft, never the frozen boundary).
    for j in range(1, 6):
        assert rec.observe(
            frames[TrailRecorder.MAX_STEPS + j], boundary_t + j * 1850, edges, None,
            in_combat=False, resource_present=True, segment=1,
        ) is None

    trail = rec.observe(
        frames[TrailRecorder.MAX_STEPS + 5], boundary_t + 10_000, edges, None,
        in_combat=True, resource_present=True, segment=1,
    )
    assert trail is not None and len(trail.steps) == TrailRecorder.MAX_STEPS
    mem = TrailMemory([trail])
    assert mem.lookup(view_signature(frames[0]))[0]['step'] == f'1/{TrailRecorder.MAX_STEPS}'
    assert mem.lookup(view_signature(frames[TrailRecorder.MAX_STEPS + 3])) == []


def test_brief_flicker_and_exploration_hud_wakeup_never_commit_or_truncate_real_approach():
    frames = _distinct_frames(123, 10)
    edges = (Edge(0, 1, 'nav_fwd', True, 0, 0),)
    rec = TrailRecorder()

    assert rec.observe(frames[0], 0, edges, None, in_combat=False, resource_present=False, segment=1) is None
    assert rec.observe(frames[1], 2000, edges, None, in_combat=False, resource_present=False, segment=1) is None
    # Brief 1-frame flicker (< VISIBLE_CONFIRM_FRAMES / VISIBLE_CONFIRM_MS) clears immediately and does not truncate.
    assert rec.observe(frames[2], 2050, edges, None, in_combat=False, resource_present=True, segment=1) is None
    assert rec.observe(frames[2], 2083, edges, None, in_combat=False, resource_present=False, segment=1) is None
    assert rec.observe(frames[2], 4000, edges, None, in_combat=False, resource_present=False, segment=1) is None

    # Multi-second pure-exploration HUD wake-up (no independent confirmation) then sustained auto-hide.
    for dt in (0, 50, VISIBLE_CONFIRM_MS + 10, 2000, 4000):
        assert rec.observe(frames[3 + (dt // 2000)], 5000 + dt, edges, None, in_combat=False, resource_present=True, segment=1) is None
    t = 9100
    for _ in range(LOSS_CONFIRM_FRAMES):
        assert rec.observe(frames[5], t, edges, None, in_combat=False, resource_present=False, segment=1) is None
        t += max(50, LOSS_CONFIRM_MS // (LOSS_CONFIRM_FRAMES - 1))
    assert rec.completed == []

    # Post-wakeup exploration continues uninterrupted until the real encounter boundary and confirmation.
    assert rec.observe(frames[6], 12000, edges, None, in_combat=False, resource_present=False, segment=1) is None
    assert rec.observe(frames[7], 14000, edges, None, in_combat=False, resource_present=False, segment=1) is None
    assert rec.observe(frames[8], 14500, edges, None, in_combat=False, resource_present=True, segment=1) is None
    trail = rec.observe(frames[9], 16500, edges, None, in_combat=True, resource_present=True, segment=1)
    assert trail is not None and len(trail.steps) >= 6
    mem = TrailMemory([trail])
    assert mem.lookup(view_signature(frames[0]))[0]['step'].startswith('1/')
    assert mem.lookup(view_signature(frames[7]))[0]['remaining_hops'] == 0


def test_counterexample_always_on_hud_with_transient_glitch_commits_full_approach():
    frames = _distinct_frames(134, 6)
    edges = (Edge(0, 1, 'nav_fwd', True, 0, 0),)
    rec = TrailRecorder()

    # Always-on HUD starts resource_present=True from frame 0.
    assert rec.observe(frames[0], 0, edges, None, in_combat=False, resource_present=True, segment=1) is None
    assert rec.observe(frames[1], 2000, edges, None, in_combat=False, resource_present=True, segment=1) is None
    # Transient 2-frame glitch (< LOSS_CONFIRM_MS) must not arm a false candidate boundary.
    assert rec.observe(frames[1], 2050, edges, None, in_combat=False, resource_present=False, segment=1) is None
    assert rec.observe(frames[1], 2100, edges, None, in_combat=False, resource_present=False, segment=1) is None
    assert rec.observe(frames[2], 4000, edges, None, in_combat=False, resource_present=True, segment=1) is None
    assert rec.observe(frames[3], 6000, edges, None, in_combat=False, resource_present=True, segment=1) is None
    trail = rec.observe(frames[4], 7500, edges, None, in_combat=True, resource_present=True, segment=1)
    assert trail is not None and len(trail.steps) == 4


@pytest.mark.parametrize('pre_steps', [0, 1])
def test_counterexample_fewer_than_two_steps_before_boundary_rejects_and_preserves_old_trail(pre_steps: int):
    frames = _distinct_frames(145 + pre_steps, 8)
    edges = (Edge(0, 1, 'nav_fwd', True, 0, 0), Edge(2000, 2, 'melee_act', True, 0, 0))

    # Prior verified real trail already stored in TrailMemory.
    prior_rec = TrailRecorder()
    prior_rec.observe(frames[0], 0, edges, None, in_combat=False, resource_present=False, segment=1)
    prior_rec.observe(frames[1], 2000, edges, None, in_combat=False, resource_present=False, segment=1)
    prior_trail = prior_rec.observe(frames[2], 4000, edges, None, in_combat=True, resource_present=True, segment=1)
    assert prior_trail is not None
    mem = TrailMemory([prior_trail])

    # New run enters boundary with < 2 steps, then fights for 6s before confirmation.
    rec = TrailRecorder()
    if pre_steps == 0:
        rec.observe(frames[3], 0, (), None, in_combat=False, resource_present=False, segment=1)
        rec.reset_draft()
    else:
        rec.observe(frames[3], 0, edges, None, in_combat=False, resource_present=False, segment=1)
    assert rec.observe(frames[4], 800, edges, None, in_combat=False, resource_present=True, segment=1) is None
    for idx, ms in enumerate((2800, 4800, 6800), start=5):
        assert rec.observe(frames[idx], ms, edges, None, in_combat=False, resource_present=True, segment=1) is None
    assert rec.observe(frames[7], 7500, edges, None, in_combat=True, resource_present=True, segment=1) is None
    assert rec.completed == []
    assert mem.export_records() == [prior_trail]


@pytest.mark.parametrize('obscured_dropout', [True, False])
def test_counterexample_mid_combat_dropouts_discontinuities_flickers_and_recovery(obscured_dropout: bool):
    frames = _distinct_frames(202, 10)
    edges = (Edge(0, 1, 'nav_fwd', True, 0, 0),)
    rec = TrailRecorder()

    rec.observe(frames[0], 0, edges, None, in_combat=False, resource_present=False, segment=1)
    rec.observe(frames[1], 2100, edges, None, in_combat=False, resource_present=False, segment=1)
    real_trail = rec.observe(frames[2], 4000, edges, None, in_combat=True, resource_present=True, segment=1)
    assert real_trail is not None and len(real_trail.steps) == 2

    # Two brief dropouts (166ms & 66ms) separated by > INTERVAL_MS, discontinuity, and repeated flickers.
    rec.observe(frames[2], 10000, edges, None, in_combat=False, resource_present=True, segment=1)
    for ms in (10035, 10068, 10101, 10134, 10167):
        assert rec.observe(frames[3], ms, edges, None, in_combat=False, resource_present=obscured_dropout, segment=1) is None
    rec.observe(frames[4], 10201, edges, None, in_combat=False, resource_present=True, segment=1)
    rec.on_discontinuity()
    assert rec.observe(frames[4], 10201 + CONTINUOUS_GAP_MS + 300, edges, None, in_combat=False, resource_present=False, segment=2) is None
    rec.observe(frames[5], 13280, edges, None, in_combat=False, resource_present=True, segment=2)
    for ms in (13313, 13346):
        assert rec.observe(frames[6], ms, edges, None, in_combat=False, resource_present=obscured_dropout, segment=2) is None
    assert rec.observe(frames[6], 13379, edges, None, in_combat=False, resource_present=True, segment=2) is None
    assert rec.observe(frames[6], 13412, edges, None, in_combat=True, resource_present=True, segment=2) is None
    assert rec.completed == [real_trail]

    # Verified sustained continuous absence exits combat and allows a fresh approach + commit.
    t = 14000
    for _ in range(LOSS_CONFIRM_FRAMES):
        assert rec.observe(frames[7], t, edges, None, in_combat=False, resource_present=False, segment=2) is None
        t += max(50, LOSS_CONFIRM_MS // (LOSS_CONFIRM_FRAMES - 1))
    assert rec.observe(frames[7], t + 100, edges, None, in_combat=False, resource_present=False, segment=2) is None
    assert rec.observe(frames[8], t + 2100, edges, None, in_combat=False, resource_present=False, segment=2) is None
    second = rec.observe(frames[9], t + 4200, edges, None, in_combat=True, resource_present=True, segment=2)
    assert second is not None and len(second.steps) == 2


@pytest.mark.parametrize('path', ['manual', 'confirmed', 'candidate'])
def test_counterexample_stale_draft_expires_across_discontinuity_while_short_gaps_survive(path: str):
    frames = _distinct_frames(303, 5)
    edges = (Edge(0, 1, 'nav_fwd', True, 0, 0), Edge(2200, 1, 'nav_fwd', False, 0, 0))
    rec = TrailRecorder()

    assert rec.observe(frames[0], 0, edges, None, in_combat=False, resource_present=False, segment=1) is None
    assert rec.observe(frames[1], 2100, edges, None, in_combat=False, resource_present=False, segment=1) is None
    if path == 'candidate':
        assert rec.observe(frames[2], 2150, edges, None, in_combat=False, resource_present=True, segment=1) is None
    rec.on_discontinuity()
    now = 2150 + TrailRecorder.MAX_TRAIL_SPAN_MS + 1
    if path == 'manual':
        assert rec.commit('test_landmark', now, edges) is None
    else:
        assert rec.observe(frames[3], now, edges, None, in_combat=True, resource_present=True, segment=2) is None
    assert rec.completed == []

    # Positive control: real navigation across a short capture discontinuity still commits cleanly.
    ok_edges = (Edge(0, 1, 'nav_fwd', True, 0, 0), Edge(5000, 1, 'nav_fwd', False, 0, 0))
    rec2 = TrailRecorder()
    rec2.observe(frames[0], 0, ok_edges, None, in_combat=False, resource_present=False, segment=1)
    rec2.on_discontinuity()
    rec2.observe(frames[1], 2100, ok_edges, None, in_combat=False, resource_present=False, segment=2)
    rec2.observe(frames[2], 4200, ok_edges, None, in_combat=False, resource_present=False, segment=2)
    good = rec2.observe(frames[3], 5000, ok_edges, None, in_combat=True, resource_present=True, segment=2)
    assert good is not None and len(good.steps) == 3


def test_counterexample_player_mixed_and_other_destination_trails_isolate_post_boundary_inputs():
    frames = _distinct_frames(404, 8)
    rec = TrailRecorder()

    # Pure player approach up to boundary; agent combat keys after boundary must not taint source='player'.
    player = _FakePlayerTrace([(0, 2100, 'nav_fwd', 1600, False)])
    agent_combat = (Edge(3000, 1, 'guard_act', True, 0, 0), Edge(3600, 1, 'guard_act', False, 0, 0))
    rec.observe(frames[0], 0, agent_combat, player, in_combat=False, resource_present=False, segment=1)
    rec.observe(frames[1], 2100, agent_combat, player, in_combat=False, resource_present=False, segment=1)
    rec.observe(frames[2], 2400, agent_combat, player, in_combat=False, resource_present=True, segment=1)
    p_trail = rec.observe(frames[3], 4000, agent_combat, player, in_combat=True, resource_present=True, segment=1)
    assert p_trail is not None and p_trail.source == 'player'
    assert all(k != 'guard_act' for s in p_trail.steps for k, _ in s.next_keys_ms)

    # Mixed traversal committed to a non-combat landmark destination even while HUD is lit.
    rec2 = TrailRecorder()
    m_edges = (Edge(0, 1, 'nav_fwd', True, 0, 0), Edge(3000, 1, 'nav_fwd', False, 0, 0))
    m_player = _FakePlayerTrace([(0, 2200, 'nav_side', 600, True)])
    rec2.observe(frames[4], 0, m_edges, m_player, in_combat=False, resource_present=False, segment=1)
    rec2.observe(frames[5], 2200, m_edges, m_player, in_combat=False, resource_present=True, segment=1)
    other = rec2.commit('landmark_gate', 2500, edges=m_edges, player_trace=m_player)
    assert other is not None and other.destination == 'landmark_gate' and other.source == 'mixed'
    mem = TrailMemory([p_trail, other])
    assert {t.destination for t in mem.export_records()} == {'combat_encounter', 'landmark_gate'}


def _run_episode_observe(episode: Episode, writer, steps) -> None:
    base, done = 100.0, Event()
    orig_observe = episode.trails.observe
    def tracked_observe(*args, **kwargs):
        try:
            return orig_observe(*args, **kwargs)
        finally:
            done.set()
    episode.trails.observe = tracked_observe
    engine = NS(condition=Condition(), cancel=Event(), latest_frame=None, signal=None, scheduler=writer, origin=base)
    detector = NS(viewport=lambda pixels: pixels, prompt_viewport=lambda pixels: pixels)
    worker = Thread(target=episode.observe, args=(engine, detector), daemon=True)
    worker.start()
    try:
        for seq, ms, pixels, gauge_fired in steps:
            done.clear()
            captured = base + ms / 1000.0
            frame = Frame(seq=seq, captured=captured, arrived=captured, pixels=pixels)
            sig = Signal(
                revision=1, seq=seq, captured=captured, arrived=captured, since=base, streak=2,
                match=DriveMatch(score=1.0, x=0, y=0, scale=1.0, anchor_score=1.0, generation=1, offset=None),
                controls=(),
            )
            with engine.condition:
                writer.reactions.gauge_fired = gauge_fired
                engine.latest_frame, engine.signal = frame, sig
                engine.condition.notify_all()
            assert done.wait(timeout=2.0), f'Episode.observe stalled on frame {seq}'
    finally:
        episode.trails.observe = orig_observe
        with engine.condition:
            engine.cancel.set()
            engine.condition.notify_all()
        worker.join(timeout=3.0)
        assert not worker.is_alive()


def test_episode_observe_end_to_end_boundary_separation_dropouts_and_observation_loss_recovery():
    meter = make_meter(width=320, height=160)
    ep = Episode((320, 160), meter, (), frozenset(), ['w', 'a', 'd', 'ctrl'])
    writer, _, _ = scheduler_fixture()
    rng = np.random.default_rng(505)

    ep.record(0, 1, 'w', True, 0, 0, None, origin='keys')
    ep.record(5000, 1, 'w', False, 0, 0, None, origin='keys')
    # Combat action dispatched after entry boundary (4100ms) and before delayed loss (6500ms).
    ep.record(5200, 2, 'ctrl', True, 0, 0, None, origin='reflex:timed_guard')
    ep.record(5900, 2, 'ctrl', False, 0, 0, None, origin='reflex:timed_guard')
    ep.record(10000, 3, 'w', True, 0, 0, None, origin='keys')

    steps = [
        (1, 0, _meter_scene(rng, None), False), (2, 2000, _meter_scene(rng, None), False), (3, 4000, _meter_scene(rng, None), False),
        # Candidate entry boundary at 4100ms; delayed loss confirms at 6500ms.
        (4, 4100, _meter_scene(rng, 0.95), False), (5, 4150, _meter_scene(rng, 0.95), False), (6, 4210, _meter_scene(rng, 0.95), False),
        (7, 6350, _meter_scene(rng, 0.95), False), (8, 6400, _meter_scene(rng, 0.95), False),
        (9, 6450, _meter_scene(rng, 0.55), False), (10, 6500, _meter_scene(rng, 0.55), False),
        # Mid-combat obscured dropout (100ms) must not create a second trail.
        (11, 8600, _meter_scene(rng, None, obscured=True), False), (12, 8650, _meter_scene(rng, None, obscured=True), False),
        (13, 8700, _meter_scene(rng, 0.55), False), (14, 8750, _meter_scene(rng, 0.55), False), (15, 8810, _meter_scene(rng, 0.55), False),
        # Sustained un-obscured absence -> ObservationLoss exits combat cleanly.
        (16, 8900, _meter_scene(rng, None), False), (17, 9050, _meter_scene(rng, None), False),
        (18, 9200, _meter_scene(rng, None), False), (19, 9380, _meter_scene(rng, None), False),
        # Second real approach after combat exit.
        (20, 10000, _meter_scene(rng, None), False), (21, 12000, _meter_scene(rng, None), False),
        (22, 12100, _meter_scene(rng, 0.95), False), (23, 12150, _meter_scene(rng, 0.95), False),
        (24, 12200, _meter_scene(rng, 0.50), False), (25, 12250, _meter_scene(rng, 0.50), False),
    ]
    _run_episode_observe(ep, writer, steps)

    assert len(ep.trails.completed) == 2
    first = ep.trails.completed[0]
    assert first.destination == 'combat_encounter' and len(first.steps) == 3
    assert all(k != 'ctrl' for s in first.steps for k, _ in s.next_keys_ms)


def test_episode_observe_unmetered_commits_on_independent_gauge_fired():
    ep = Episode((320, 160), None, (), frozenset(), ['w', 'a', 'd'])
    writer, _, _ = scheduler_fixture()
    frames = _distinct_frames(606, 6, shape=(160, 320, 3))
    ep.record(0, 1, 'w', True, 0, 0, None, origin='keys')

    steps = [
        (1, 0, frames[0], False),
        (2, 2000, frames[1], False),
        (3, 4000, frames[2], False),
        (4, 6000, frames[3], True),
        # Brief gauge re-arm dropout (< LOSS_CONFIRM_MS) must not double-commit.
        (5, 6050, frames[4], False),
        (6, 6100, frames[4], False),
        (7, 6150, frames[5], True),
    ]
    _run_episode_observe(ep, writer, steps)

    assert len(ep.trails.completed) == 1
    assert ep.trails.completed[0].destination == 'combat_encounter'
    assert len(ep.trails.completed[0].steps) == 3
