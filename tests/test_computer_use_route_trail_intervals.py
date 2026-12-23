"""Generic counterexample tests for trail interval attribution, expiration, and recovery."""
from __future__ import annotations

import numpy as np
import pytest

from src.computer_use.fast_actor.learning.recording import Episode
from src.computer_use.fast_actor.learning.recording_types import Edge
from src.computer_use.fast_actor.route_memory import view_signature
from src.computer_use.fast_actor.route_trail import TrailMemory, TrailRecorder
from src.computer_use.realtime.player_evidence import PlayerTimeline
from tests.test_computer_use_combat_observation import make_meter
from tests.test_computer_use_live_cadence import scheduler_fixture
from tests.test_computer_use_route_trail_admission import _meter_scene, _run_episode_observe


def _scenes(seed: int, count: int) -> list[np.ndarray]:
    rng = np.random.default_rng(seed)
    return [rng.integers(0, 256, size=(180, 320, 3), dtype=np.uint8) for _ in range(count)]


def _feed(rec: TrailRecorder, img: np.ndarray, ms: int, edges, *, visible: bool = False,
          loss: bool = False, seg: int = 1, lost: bool = False, player=None):
    snap = tuple(e for e in edges if e.ms <= ms)
    return rec.observe(
        img, ms, snap, player,
        in_combat=loss, resource_present=visible, segment=seg, observation_lost=lost,
    )


@pytest.mark.parametrize('explicit_lost', [True, False])
@pytest.mark.parametrize('extra_absent', [False, True])
def test_first_frame_recovery_after_verified_absence_never_overwrites_real_trail(
    explicit_lost: bool, extra_absent: bool,
):
    imgs = _scenes(810, 8)
    # Ordinary non-reflex input ('engage') verifies the fix is in the state machine, not just origin filtering.
    edges = (
        Edge(0, 1, 'travel', True, 0, 0), Edge(2200, 1, 'travel', False, 0, 0),
        Edge(3300, 2, 'engage', True, 0, 0), Edge(6600, 2, 'engage', False, 0, 0),
    )
    rec = TrailRecorder()
    _feed(rec, imgs[0], 0, edges)
    _feed(rec, imgs[1], 2100, edges)
    first = _feed(rec, imgs[2], 2200, edges, visible=True, loss=True)
    assert first is not None
    mem = TrailMemory([first])

    for ms in (2400, 2550, 2700, 2850):
        _feed(rec, imgs[3], ms, edges, lost=explicit_lost and ms == 2850)
    if extra_absent:
        _feed(rec, imgs[3], 2900, edges)
    for ms in range(2950, 6800, 50):
        img = imgs[4] if ms < 4750 else imgs[5] if ms < 6550 else imgs[6]
        _feed(rec, img, ms, edges, visible=True)
    second = _feed(rec, imgs[7], 6800, edges, visible=True, loss=True)
    assert second is None
    assert mem.export_records() == [first]
    assert mem.lookup(view_signature(imgs[0]))[0]['step'] == '1/2'
    assert mem.lookup(view_signature(imgs[4])) == []


@pytest.mark.parametrize('mode', ['old', 'short', 'immediate', 'extra', 'walk'])
def test_episode_observe_verified_absence_recovery_and_candidate_timeout_modes(mode: str):
    writer, _, _ = scheduler_fixture()
    ep = Episode((320, 160), make_meter(), (), frozenset(), ['w', 'a', 'ctrl'])
    rng = np.random.default_rng(820)
    plan: list[tuple[int, float | None]] = [(0, None), (2100, None), (2200, 0.95), (2250, 0.95), (2300, 0.95)]
    ep.record(0, 1, 'w', True, 0, 0, None, origin='keys')
    ep.record(2150, 1, 'w', False, 0, 0, None, origin='keys')
    if mode in ('old', 'short'):
        resumed_at = TrailRecorder.MAX_TRAIL_SPAN_MS + 2400 if mode == 'old' else 2600
        plan += [(resumed_at + dt, lvl) for dt, lvl in [(0, 0.95), (50, 0.95), (100, 0.95), (150, 0.5), (200, 0.5), (250, 0.5)]]
    else:
        plan += [(2350, 0.6), (2400, 0.6), (2450, 0.6), (2500, 0.6), (2550, 0.6),
                 (2600, None), (2750, None), (2900, None), (3050, None)]
        if mode == 'extra':
            plan.append((3100, None))
        if mode == 'walk':
            plan += [(3100, None), (5100, None)]
            ep.record(3120, 2, 'a', True, 0, 0, None, origin='keys')
            ep.record(5160, 2, 'a', False, 0, 0, None, origin='keys')
        t0 = 5200 if mode == 'walk' else 3150
        plan += [(t0 + dt, 0.95) for dt in range(0, 3900, 100)] + [(t0 + dt, 0.5) for dt in (3900, 3950, 4000)]
        ep.record(t0 + 100, 3, 'ctrl', True, 0, 0, None, origin='reflex:timed_guard')
        ep.record(t0 + 3700, 3, 'ctrl', False, 0, 0, None, origin='reflex:timed_guard')

    frames = [(i, ms, _meter_scene(rng, lvl), False) for i, (ms, lvl) in enumerate(plan, 1)]
    _run_episode_observe(ep, writer, frames)
    saved = ep.trails.completed
    mem = TrailMemory(saved)
    if mode == 'old':
        assert saved == []
    elif mode == 'short':
        assert len(saved) == 1 and saved[0].steps[0].next_keys_ms == [('w', 2100)]
    elif mode in ('immediate', 'extra'):
        assert len(saved) == 1
        assert mem.lookup(view_signature(frames[0][2]))[0]['next_keys_ms'] == [['w', 2100]]
        restored = next(img for _, ms, img, _ in frames if ms == 3150)
        assert mem.lookup(view_signature(restored)) == []
    else:
        assert len(saved) == 2
        assert [s.next_keys_ms for s in saved[1].steps] == [[('a', 1980)], [('a', 60)]]


@pytest.mark.parametrize('mode', ['resumed', 'continuous_wait', 'oldest_expired', 'short_interruption'])
def test_candidate_expiry_enforces_absolute_step_timestamps_without_revival(mode: str):
    imgs = _scenes(830, 6)
    span = TrailRecorder.MAX_TRAIL_SPAN_MS
    edges = (Edge(0, 1, 'travel', True, 0, 0), Edge(2190, 1, 'travel', False, 0, 0))
    rec = TrailRecorder()
    _feed(rec, imgs[0], 0, edges)
    _feed(rec, imgs[1], 2100, edges)
    for ms in (2200, 2250, 2300):
        _feed(rec, imgs[2], ms, edges, visible=True)
    rec.on_discontinuity()

    now = 2301 + span
    if mode == 'resumed':
        for ms in (now, now + 50, now + 100):
            _feed(rec, imgs[3], ms, edges, visible=True, seg=2)
        now += 150
    elif mode == 'oldest_expired':
        now = span + 50
    elif mode == 'short_interruption':
        now = 3000
    elif mode == 'continuous_wait':
        for ms in range(2450, now, 150):
            _feed(rec, imgs[2], ms, edges, visible=True, seg=2)
    trail = _feed(rec, imgs[4], now, edges, visible=True, loss=True, seg=2)
    assert (trail is not None) == (mode == 'short_interruption')


def test_candidate_partial_prefix_expiry_realigns_offsets_and_recomputes_source():
    imgs = _scenes(840, 6)
    span = TrailRecorder.MAX_TRAIL_SPAN_MS
    p = PlayerTimeline({'travel'})
    p.sample(dict(available=True, events=[
        dict(source='player', control='travel', down=True, at_ms=0),
        dict(source='player', control='travel', down=False, at_ms=2500),
    ]), 10_000)
    edges = (
        Edge(5000, 1, 'travel', True, 0, 0, origin='keys'),
        Edge(7500, 1, 'travel', False, 0, 0, origin='keys'),
        Edge(10_000, 2, 'combat_btn', True, 0, 0, origin='keys'),
        Edge(12_000, 2, 'combat_btn', False, 0, 0, origin='keys'),
    )
    rec = TrailRecorder()
    _feed(rec, imgs[0], 0, edges, player=p)
    _feed(rec, imgs[1], 5000, edges, player=p)
    _feed(rec, imgs[2], 7100, edges, player=p)
    # Candidate boundary frozen at 7600ms: step 0 (0ms, player), step 1 (5000ms, agent), step 2 (7100ms, agent).
    for ms in (7600, 7650, 7720):
        _feed(rec, imgs[3], ms, edges, visible=True, player=p)
    # Confirm at span + 50ms: step 0 (0ms) expires, steps 1 & 2 survive and re-align to [0, 2100] with source='agent'.
    trail = _feed(rec, imgs[4], span + 50, edges, visible=True, loss=True, seg=2, player=p)
    assert trail is not None
    assert trail.source == 'agent'
    assert [s.offset_ms for s in trail.steps] == [0, 2100]
    assert all(k != 'combat_btn' for s in trail.steps for k, _ in s.next_keys_ms)


@pytest.mark.parametrize(
    ('mode', 'expected_source', 'expected_ms'),
    [
        ('guard_only', None, None),
        ('cue_only', None, None),
        ('manual', 'agent', 400),
        ('unstuck', 'agent', 400),
        ('interact', 'agent', 400),
        ('same', 'agent', 800),
        ('transfer', 'agent', 800),
        ('player', 'player', 500),
    ],
)
def test_combat_reflex_origins_excluded_without_affecting_same_key_navigation_unstuck_interact_or_player(
    mode: str, expected_source: str | None, expected_ms: int | None,
):
    imgs = _scenes(850, 5)
    edges: list[Edge] = []
    player = None

    def pair(start: int, end: int, origin: str, *, transferred: bool = False) -> None:
        edges.extend([
            Edge(start, 1, 'd', True, 0, 0, origin=origin),
            Edge(end, 1, 'd', False, 0, 0, origin='transferred' if transferred else origin, transferred=transferred),
        ])

    if mode in ('same', 'transfer'):
        pair(50, 550, 'keys')
    if mode == 'player':
        player = PlayerTimeline({'d'})
        player.sample(dict(available=True, events=[
            dict(source='player', control='d', down=True, at_ms=50),
            dict(source='player', control='d', down=False, at_ms=550),
        ]), 3000)
    origin_map = {
        'manual': 'keys', 'unstuck': 'reflex:stillness', 'interact': 'reflex:key_prompt',
        'cue_only': 'reflex:cue:12:d:below:left_bar',
    }
    pair(850, 1250, origin_map.get(mode, 'reflex:timed_guard'), transferred=mode == 'transfer')
    if mode in ('same', 'transfer'):
        pair(1500, 1800, 'keys')

    rec = TrailRecorder()
    _feed(rec, imgs[0], 0, edges, player=player)
    _feed(rec, imgs[1], 2100, edges, player=player)
    _feed(rec, imgs[2], 2400, edges, visible=True, player=player)
    trail = _feed(rec, imgs[3], 2800, edges, visible=True, loss=True, player=player)
    if expected_source is None:
        assert trail is None
    else:
        assert trail is not None
        assert trail.source == expected_source
        assert trail.steps[0].next_keys_ms == [('d', expected_ms)]


def test_cross_step_combat_reflex_and_transferred_release_contribute_zero_while_keys_survive():
    imgs = _scenes(860, 5)
    edges = (
        Edge(0, 1, 'w', True, 0, 0, origin='keys'),
        Edge(1900, 1, 'mouse_right', True, 0, 0, origin='reflex:timed_guard'),
        Edge(2250, 1, 'mouse_right', False, 0, 0, origin='transferred', transferred=True),
        Edge(4100, 1, 'w', False, 0, 0, origin='transferred', transferred=True),
    )
    rec = TrailRecorder()
    _feed(rec, imgs[0], 0, edges)
    _feed(rec, imgs[1], 2000, edges)
    _feed(rec, imgs[2], 4000, edges)
    _feed(rec, imgs[3], 4200, edges, visible=True)
    trail = _feed(rec, imgs[4], 4500, edges, visible=True, loss=True)
    assert trail is not None and len(trail.steps) == 3
    assert [s.next_keys_ms for s in trail.steps] == [[('w', 2000)], [('w', 2000)], [('w', 100)]]


@pytest.mark.parametrize(('instant', 'expected_dx'), [(1999, 75), (2000, 75), (2001, 75), (4300, 0), (4301, 0)])
def test_instantaneous_yaw_never_double_counts_or_leaks_boundary_timestamp(instant: int, expected_dx: int):
    imgs = _scenes(870, 5)
    edges = (
        Edge(0, 1, 'travel', True, 0, 0),
        Edge(instant, 1, 'move_relative', False, 75, 0),
        Edge(4300, 1, 'travel', False, 0, 0),
    )
    rec = TrailRecorder()
    for i, ms in enumerate((0, 2000, 4000)):
        _feed(rec, imgs[i], ms, edges)
    _feed(rec, imgs[3], 4300, edges, visible=True)
    trail = _feed(rec, imgs[4], 4800, edges, visible=True, loss=True)
    assert trail is not None
    assert sum(s.next_yaw_dx for s in trail.steps) == expected_dx
    assert [s.next_keys_ms for s in trail.steps] == [[('travel', 2000)], [('travel', 2000)], [('travel', 300)]]


@pytest.mark.parametrize(
    ('instant', 'expected_pointers'),
    [(2000, [False, True, False]), (4300, [False, False, False]), (4301, [False, False, False])],
)
def test_real_player_timeline_half_open_pointer_and_zero_duration_boundary_agent_press(
    instant: int, expected_pointers: list[bool],
):
    imgs = _scenes(880, 5)
    p = PlayerTimeline({'travel', 'move_relative', 'engage'})
    events = [
        dict(control=k, source='player', at_ms=t, down=d)
        for k, t, d in [('travel', 0, True), ('travel', 4400, False),
                        ('mouse_move', instant, False), ('engage', 4550, True), ('engage', 4850, False)]
    ]
    p.sample(dict(available=True, events=sorted(events, key=lambda e: e['at_ms'])), 5000)
    # Agent presses at exact boundary 4300ms (0ms duration before boundary) -> must not taint source='player'.
    edges = (Edge(4300, 1, 'incoming', True, 0, 0), Edge(4800, 1, 'incoming', False, 0, 0))
    rec = TrailRecorder()
    for i, ms in enumerate((0, 2000, 4000)):
        _feed(rec, imgs[i], ms, edges, player=p)
    rec.observe_camera(-0.20)
    _feed(rec, imgs[3], 4300, edges, visible=True, player=p)
    rec.observe_camera(0.60)
    trail = _feed(rec, imgs[4], 5000, edges, visible=True, loss=True, player=p)
    assert trail is not None
    assert trail.source == 'player'
    assert [s.source for s in trail.steps] == ['player', 'player', 'player']
    assert [s.next_keys_ms for s in trail.steps] == [[('travel', 2000)], [('travel', 2000)], [('travel', 300)]]
    assert [s.pointer_turned for s in trail.steps] == expected_pointers
    assert trail.steps[-1].camera_turn_vp == 0.2


def test_right_boundary_same_ms_press_release_never_fabricates_hold_or_taints_real_player():
    imgs = _scenes(890, 4)
    edges = tuple(Edge(2000, 1, 'engage', down, 0, 0, origin='keys') for down in (True, False))

    # Without player input, a zero-duration press+release at t=2000 must not fabricate a 2000ms hold or trail.
    rec_no_player = TrailRecorder()
    admitted = None
    for i, t in enumerate((0, 2000, 2200, 2400)):
        admitted = _feed(rec_no_player, imgs[i], t, edges, visible=t >= 2200, loss=t == 2400)
    assert admitted is None
    assert TrailMemory(rec_no_player.completed).lookup(view_signature(imgs[0])) == []

    # With real PlayerTimeline travel 0..2400, source must stay pure 'player' with no fabricated 'engage' key.
    player = PlayerTimeline({'travel'})
    player.sample(dict(available=True, events=[
        dict(source='player', control='travel', down=True, at_ms=0),
        dict(source='player', control='travel', down=False, at_ms=2400),
    ]), 3000)
    rec_player = TrailRecorder()
    for i, t in enumerate((0, 2000, 2200, 2400)):
        admitted = _feed(rec_player, imgs[i], t, edges, visible=t >= 2200, loss=t == 2400, player=player)
    assert admitted is not None
    assert admitted.source == 'player'
    assert [s.source for s in admitted.steps] == ['player', 'player']
    assert [s.next_keys_ms for s in admitted.steps] == [[('travel', 2000)], [('travel', 200)]]
    hints = TrailMemory([admitted]).lookup(view_signature(imgs[0]))
    assert len(hints) == 1
    assert hints[0]['source'] == 'player'
    assert hints[0]['next_keys_ms'] == [['travel', 2000]]


def test_same_ms_release_then_repress_and_cross_step_boundary_preserve_exact_holds_and_lookup():
    imgs = _scenes(895, 5)
    # Key 'travel' held 0..2000, released and immediately re-pressed at exact boundary 2000ms, held across 2000..4200.
    # Same-ms combat reflex press+release at 2000ms and transferred release at 4200ms are handled in order.
    edges = (
        Edge(0, 1, 'travel', True, 0, 0, origin='keys'),
        Edge(2000, 1, 'travel', False, 0, 0, origin='keys'),
        Edge(2000, 1, 'travel', True, 0, 0, origin='keys'),
        Edge(2000, 1, 'guard', True, 0, 0, origin='reflex:timed_guard'),
        Edge(2000, 1, 'guard', False, 0, 0, origin='transferred', transferred=True),
        Edge(4200, 1, 'travel', False, 0, 0, origin='transferred', transferred=True),
    )
    rec = TrailRecorder()
    _feed(rec, imgs[0], 0, edges)
    _feed(rec, imgs[1], 2000, edges)
    _feed(rec, imgs[2], 4000, edges)
    _feed(rec, imgs[3], 4200, edges, visible=True)
    trail = _feed(rec, imgs[4], 4500, edges, visible=True, loss=True)
    assert trail is not None
    assert trail.source == 'agent'
    assert [s.next_keys_ms for s in trail.steps] == [[('travel', 2000)], [('travel', 2000)], [('travel', 200)]]
    mem = TrailMemory([trail])
    assert mem.lookup(view_signature(imgs[0]))[0]['next_keys_ms'] == [['travel', 2000]]
    assert mem.lookup(view_signature(imgs[1]))[0]['next_keys_ms'] == [['travel', 2000]]
    assert mem.lookup(view_signature(imgs[2]))[0]['next_keys_ms'] == [['travel', 200]]
