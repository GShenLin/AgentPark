"""A visual cue can depend on dispatched input, with time measured at capture."""
from types import SimpleNamespace as NS

import numpy as np
import pytest

from src.computer_use.contracts import ComputerUseError
from src.computer_use.realtime.action_space import CombatReflex
from src.computer_use.realtime.camera_motion import CameraMotion
from src.computer_use.realtime.chunk_runner import ChunkRunner
from src.computer_use.realtime.color_cues import ColorOnsets, CueEdge, HoldCondition
from src.computer_use.realtime.drive_contracts import Drive, DriveMatch
from src.computer_use.realtime.drive_feedback import HoldHistory
from src.computer_use.realtime.drive_reactions import DriveReactions
from tests.test_computer_use_live_cadence import REGION, RULES, scheduler_fixture


def test_latest_press_must_be_real_long_enough_and_visible_at_capture():
    h = HoldHistory()
    live = HoldCondition(control='w', min_ms=500)
    recent = HoldCondition(control='w', min_ms=500, released_within_ms=300)
    assert not h.match(live, .85)
    h.record('w', True, 1.)
    h.record('w', False, 2.)
    h.record('w', True, 2.2)
    assert not h.match(live, 1.49)
    assert h.match(live, 1.5) == dict(control='w', held_ms=500, released_ms=None)
    assert not h.match(live, 2.)
    assert h.match(recent, 2.1) == dict(control='w', held_ms=1000, released_ms=100)
    assert not h.match(recent, 2.25)
    h.record('w', False, 2.95)
    assert h.match(recent, 3.24)
    assert not h.match(recent, 3.26)
    h.clear()
    assert not h.match(recent, 3.)


def test_scheduler_only_accepts_matching_dispatched_control():
    w, edges, tick = scheduler_fixture()
    cue = dict(RULES[0], after_hold=dict(control='w', min_ms=400))
    w.pending = 1, Drive(view='pan', keys=['w'], cues=[cue])
    tick(1.)
    tick(1.2, 0)
    assert w.down == {'w'} and not w.chunks.cue_events
    tick(1.42, 0)
    assert w.down == {'a'}
    assert w.review_snapshot()['recent_reactions'][-1]['after_hold']['held_ms'] == 420
    w.release()
    assert not w.reactions.holds.match(HoldCondition(control='w', min_ms=50), 1.42)


def test_filtered_rule_cannot_hide_simultaneous_valid_cue():
    cues = [dict(RULES[0], after_hold=dict(control='w', min_ms=400)), dict(RULES[0], control='d')]
    drive = Drive(view='pan', keys=[], cues=cues)
    sensor = ColorOnsets(drive.cues, 1.)
    img = np.zeros((24, 24, 3), dtype=np.uint8)
    sensor.observe(img, 1.)
    img[:, :, 1] = 255
    sensor.observe(img, 1.1)
    assert sensor.edges == [CueEdge(0), CueEdge(1)]
    match = DriveMatch(score=1, x=0, y=0, scale=1, anchor_score=1, generation=1, offset=None,
                       cue_edges=tuple(sensor.edges))
    chunks = ChunkRunner()
    worker = DriveReactions(chunks, CombatReflex(), None, camera=CameraMotion(track_pitch=False))
    worker.observe(drive, NS(seq=3, captured=1.1, match=match), 1.15, pending=False)
    assert chunks.active_controls(1.15)[0] == {'d'}
    assert chunks.cue_events[-1]['cue_index'] == 1


def test_hold_must_belong_to_scope():
    rule = dict(RULES[0], after_hold=dict(control='q', min_ms=400))
    drive = Drive(view='pan', keys=[], cues=[rule])
    with pytest.raises(ComputerUseError, match='authorized'):
        drive.authorize(NS(area=REGION, controls=['a']))
