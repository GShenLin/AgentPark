"""Local calibration lifecycle and visual handoff on a changing, synthetic scene."""
from dataclasses import replace
import threading
from types import SimpleNamespace

import cv2
import numpy as np
import pytest

from src.runtime_cancellation import CancellationRequested
from src.computer_use.contracts import ComputerUseError, Observation
from src.computer_use.realtime.cues import CueBank
from src.computer_use.realtime.policy import Policy, Tracker
from src.computer_use.realtime.scheduler import Scheduler
from src.computer_use.realtime.vision import Detector


WINDOW = dict(id=3, app='fixture', title='test', pid=42, process_started='now', is_foreground=True)
TARGET = dict(x=64, y=32, width=20, height=20)
ANCHOR = dict(x=4, y=8, width=20, height=20)
SEARCH = dict(x=35, y=24, width=116, height=60)
CONFIG = dict(target=TARGET, anchor=ANCHOR, search=SEARCH, zone=SEARCH, control='f', max_actions=1)
PAUSED = Policy(**CONFIG, tuning=dict(paused=True))
WALK = Policy(**CONFIG, approach=dict(key='w', max_ms=450, overlap_ms=70))


def scene(*, hud=True, target=True):
    img = np.zeros((100, 160, 4), dtype=np.uint8)
    if hud:
        img[10:22, 7:19, :3] = 210
        img[11:15, 11:17, :3] = 0
    if target:
        img[32:52, 64:84, :3] = np.random.default_rng(3).integers(0, 255, (20,20,1))
    return img


def reference(img):
    return Observation('owner', WINDOW, (0,0,160,100), [], [1], 0., 0, True, None, WINDOW,
                       dict(image_profile='crisp'), image_width=160, image_height=100,
                       root_id=(1,), reference_image=cv2.imencode('.png', img)[1].tobytes())


@pytest.fixture
def calibration():
    clock = [0.]
    bank = CueBank(lambda: clock[0])
    ref = reference(scene())
    detector = Detector(ref, PAUSED)
    key = bank.remember(ref, PAUSED, detector, None)
    return bank, clock, ref, detector, key


def test_calibrated_cue_handoff_requires_live_cue_and_fresh_scene(calibration):
    bank, clock, _, original, key = calibration
    obs = reference(scene(target=False))
    cue = bank.require(key, obs, WALK)
    assert not np.shares_memory(cue.target, original.patch) and not np.shares_memory(cue.anchor, original.anchor)
    detector = Detector(obs, WALK, cue=cue)
    tracker = Tracker(WALK)
    edges = []
    device = SimpleNamespace(verify_reflex=lambda *_: True, reflex_edge=lambda k, down: edges.append((k,down)))
    scheduler = Scheduler(WALK, device, SimpleNamespace(dispatched=lambda *_: None), 0., clock=lambda: clock[0])
    def tick(ms, **changes):
        clock[0] = ms/1000
        frame = scene(**changes)
        match, roi = detector.detect(frame)
        assert not np.shares_memory(frame, roi)
        s = tracker.observe(ms,clock[0],0,match,dict(player_available=True),WALK.tuning,captured=clock[0])
        scheduler.tick(s,0,WALK.tuning,lambda: False)
    tick(10, target=False)
    tick(30, target=False)
    tick(50)
    tick(70, target=False)
    tick(90)
    assert edges == [('w',True)]
    tick(110)
    tick(140)
    assert edges == [('w',True),('f',True)]
    tick(181)
    tick(190, hud=False)
    assert edges == [('w',True),('f',True),('w',False),('f',False)]
    assert scheduler.finished and scheduler.stats()['handoff_gap_ms'] == -71


@pytest.mark.parametrize('change', [
    dict(owner='different'), dict(window=dict(WINDOW, id=4)), dict(window=dict(WINDOW, pid=52)),
    dict(window=dict(WINDOW, process_started='later')), dict(window=dict(WINDOW, app='other')),
    dict(rect=(10,10,170,110)), dict(image_width=320), dict(root_id=(2,)),
    dict(options=dict(image_profile='fast')),
])
def test_calibration_cannot_be_retargeted(calibration, change):
    bank, _, ref, _, key = calibration
    with pytest.raises(ComputerUseError, match='mismatched cue'):
        bank.require(key, replace(ref, **change), WALK)


@pytest.mark.parametrize('change', [dict(control='e'), dict(anchor=dict(ANCHOR, x=7)),
                                    dict(target=dict(TARGET, y=22)), dict(anchor=None)])
def test_calibration_locks_templates_and_action(calibration, change):
    bank, _, ref, _, key = calibration
    with pytest.raises(ComputerUseError):
        bank.require(key, ref, Policy(**{**CONFIG, **change}))


def test_changed_scene_rejected_before_walking_even_if_target_remains_visible(calibration):
    bank, _, _, _, key = calibration
    img = scene()
    img[8:28,4:24,:3] = 255 - img[8:28,4:24,:3]
    obs = reference(img)
    with pytest.raises(ComputerUseError, match='anchor'):
        Detector(obs, WALK, cue=bank.require(key, obs, WALK))


def test_calibration_bounded_time_capacity_and_cancel(calibration):
    bank, clock, ref, detector, first = calibration
    for _ in range(16):
        last = bank.remember(ref, PAUSED, detector, None)
    with pytest.raises(ComputerUseError):
        bank.require(first, ref, WALK)
    bank.forget('other')
    clock[0] = 899.999
    assert bank.require(last, ref, WALK)
    clock[0] = 900.
    with pytest.raises(ComputerUseError):
        bank.require(last, ref, WALK)
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(CancellationRequested):
        bank.remember(ref, PAUSED, detector, cancel)
    with pytest.raises(ComputerUseError):
        bank.remember(ref, Policy(**CONFIG), detector, None)
