"""Forward calibration, route decisions and real scheduler handoff."""
from threading import Condition, Event
from types import SimpleNamespace

import cv2
import numpy as np
import pytest

from src.computer_use.fast_actor.forward_geometry import ForwardCalibration
from src.computer_use.fast_actor.route_watch import RouteEvidence, RouteWatch, travel_epoch
from src.computer_use.fast_actor.terrain import Corridor, Terrain, terrain_evidence
from src.computer_use.realtime.drive_contracts import Drive
from tests.test_computer_use_live_cadence import scheduler_fixture


def test_measures_forward_only_on_verified_bilateral_expansion():
    texture = np.random.default_rng(4).integers(0, 256, (240, 400, 3), dtype=np.uint8)
    cal = ForwardCalibration()
    for i in range(5):
        cal.observe(texture, i/10, i, 0, None)
    for i in range(5):
        # Pan across the same texture, no outward motion.
        cal.observe(np.roll(texture, i*4, axis=1), 1+i/10, 10+i, 1, 'i')
    assert cal.profile is None
    for i in range(5):
        matrix = cv2.getRotationMatrix2D((160, 100), 0, 1+i*.025)
        img = cv2.warpAffine(texture, matrix, (400, 240))
        cal.observe(img, 2+i/10, 20+i, 2, 'i')
    assert cal.profile['axis_x'] == pytest.approx(.4, abs=.03)
    assert cal.profile['control'] == 'i'
    assert cal.profile['left'][0] < 0 < cal.profile['right'][0]
    assert cal.profile['idle_noise'] == pytest.approx(0, abs=.001)


def test_divider_requires_obstacle_not_character_or_flicker():
    depth = np.tile(np.linspace(0, 1, 128, dtype=np.float32)[:, None], (1, 128))
    labels = np.full(depth.shape, 6)
    labels[:, 48:80] = 12
    depth[:, 48:80] = .92
    avatar = terrain_evidence(labels, depth, (640, 360))
    assert len(avatar.corridors) == 2 and not avatar.divider
    labels[:, 48:80] = 0
    fork = terrain_evidence(labels, depth, (640, 360))
    assert fork.divider
    watch = RouteEvidence()
    for i, view in enumerate((fork, avatar, avatar, fork)):
        assert watch.observe(view, i*.25, 1, .48) is None
    assert watch.observe(fork, 1., 1, .48) == 'split_around_obstacle'


def test_forward_reference_changes_choice_and_gaps_break_confirmation():
    path = Terrain((Corridor(70, 220, 130, False),), (), width=640)
    watch = RouteEvidence()
    for i in range(3):
        assert not watch.observe(path, i*.25, 1, .3)
    assert not watch.observe(path, .9, 1, .52)
    assert not watch.observe(path, 1.2, 2, .52)
    assert not watch.observe(path, 2.2, 2, .52)
    assert watch.observe(path, 2.5, 2, .52) == 'path_left'
    assert not watch.observe(path, 2.8, 2, None)


def test_adjacent_landing_preserves_side_stair_evidence_without_inventing_a_fork():
    watch = RouteEvidence()
    stairs = Terrain((Corridor(120, 195, 152, True),), (), width=640)
    landing = Terrain((Corridor(325, 420, 236, False),), (), ((35, 163, 160, 115),), 640)
    assert watch.observe(stairs, 36.561, 1, .472) is None
    assert watch.observe(landing, 36.828, 1, .472) == 'path_left'
    assert watch.observe(landing, 37.111, 2, .472) is None
    assert watch.observe(landing, 37.4, 2, .472) is None


def active():
    w, edges, tick = scheduler_fixture()
    w.pending = 1, Drive(view='pan', keys=['w'], travel=True, review_ms=3000)
    tick(1.)
    tick(1.3)
    sig = SimpleNamespace(revision=1, seq=1300, captured=1.3, match=w.last_match)
    e = SimpleNamespace(condition=Condition(), scheduler=w, signal=sig, revision=1, active=True,
                        awaiting_foreground=False, cancel=Event(), frame_age_limit=.35)
    return e, edges, tick


def test_brake_releases_on_writer_tick_invalidates_review_and_waits_for_post_release(monkeypatch):
    engine, edges, tick = active()
    monkeypatch.setattr('src.computer_use.fast_actor.route_watch.perf_counter', lambda: 1.4)
    w = engine.scheduler
    epoch = travel_epoch(engine)
    review = w.visual.begin_review(1100)
    with engine.condition:
        assert RouteWatch(None).interrupt(engine, epoch, engine.signal, 'path_left')
    assert review.is_set() and edges == [('w', True)]
    assert w.awaiting_feedback_frame(1.3)
    assert w.visual.expired(1100, measuring=False, tracking=False) == 'route_check'
    tick(1.41)
    assert edges == [('w', True), ('w', False)]
    assert w.awaiting_feedback_frame(1.4) and not w.awaiting_feedback_frame(1.42)
    assert w.state_snapshot()['travel'] == 'route_check'
    assert w.state_snapshot()['route_check']['reason'] == 'alignment_changed'
    assert w.visual.pending()[-1]['effect'] == 'alignment_changed'
    assert w.travel.stops == 0
    w.pending = 2, Drive(view='pan', keys=['a'], travel=True)
    tick(1.5, generation=2)
    assert edges[-1] == ('a', True) and w.travel.route_check is None


@pytest.mark.parametrize('change', ['age', 'combat', 'pending', 'focus', 'cancel', 'player'])
def test_no_late_or_competing_brake(change, monkeypatch):
    e, edges, tick = active()
    w = e.scheduler
    epoch = travel_epoch(e)
    assert epoch and epoch[-1] == 'w'
    monkeypatch.setattr('src.computer_use.fast_actor.route_watch.perf_counter',
                        lambda: 1.8 if change == 'age' else 1.4)
    if change == 'combat':
        w._policy_combat = True
    elif change == 'pending':
        w.pending = 2, Drive(view='pan', keys=['a'])
    elif change == 'focus':
        e.awaiting_foreground = True
    elif change == 'cancel':
        e.cancel.set()
    elif change == 'player':
        w.partner = SimpleNamespace(player=SimpleNamespace(shared_state=lambda: (2, {'a'})))
    with e.condition:
        assert not RouteWatch(None).interrupt(e, epoch, e.signal, 'landing')
    assert not w.travel.stopped and edges == [('w', True)]
