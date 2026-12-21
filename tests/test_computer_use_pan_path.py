"""A timed pan path shares the clock and the input authority of the actor."""
from types import SimpleNamespace

import pytest

from src.computer_use.contracts import ComputerUseError
from src.computer_use.fast_actor.live import live_tool
from src.computer_use.realtime.drive import Drive
from tests.test_computer_use_live_cadence import RULES, scheduler_fixture


def test_pan_segments_with_button_breaks_and_variable_capture_cadence():
    writer, keys, tick = scheduler_fixture()
    motion = []
    writer.device.relative = lambda x, y: motion.append((x, y))
    drive = Drive(view='pan', keys=[], yaw=-400, pan_ms=250, turns=[
        dict(at_ms=450, yaw=800, pan_ms=210), dict(at_ms=940, pitch=-320, pan_ms=200)],
        chunk=dict(steps=[dict(control='w', duration_ms=360),
                          dict(control='d', at_ms=435, duration_ms=240)]))
    assert drive.review_delay_ms == 1360
    writer.pending = (1, drive)
    for i in range(0, 424, 13):
        tick(1. + i/1000)
    assert sum(x for x, _ in motion) == -100
    assert not writer.down
    for i in (450, 570, *range(591, 1300, 13)):
        tick(1. + i/1000)
    assert sum(x for x, _ in motion) == 68 and sum(y for _, y in motion) == -64
    assert max(abs(x) for x, _ in motion) <= 40
    assert keys == [('w', True), ('w', False), ('d', True), ('d', False)]


def test_actor_can_cancel_an_upcoming_segment_before_it_starts():
    writer, keys, tick = scheduler_fixture()
    motion = []
    writer.device.relative = lambda x, y: motion.append((x, y))
    drive = Drive(view='pan', keys=[], turns=[dict(at_ms=250, yaw=-400, pan_ms=450)],
                  cues=[dict(RULES[0], end_pan=True)])
    writer.pending = (1, drive)
    tick(1.)
    tick(1.2, 0)
    tick(1.3)
    tick(1.72)
    assert not motion
    assert keys == [('a', True), ('a', False)]
    assert writer.chunks.cue_events[-1]['cancelled_pan_counts'] == (-180, 0)


def test_pan_paths_require_relative_control_and_disjoint_intervals():
    turn = dict(at_ms=100, yaw=400)
    drive = Drive(view="pan", keys=[], turns=[turn])
    with pytest.raises(ComputerUseError):
        drive.authorize(SimpleNamespace(controls=['d']))
    props = live_tool(['d'])['parameters']['properties']['drive']['properties']
    assert 'turns' not in props
    props = live_tool(['move_relative'])['parameters']['properties']['drive']['properties']
    assert 'turns' in props
    for opts in (dict(view='search', turns=[turn]), dict(view='pan', yaw=-200, turns=[turn]),
                 dict(view='pan', turns=[turn, turn]), dict(view='pan', turns=[dict(at_ms=0)])):
        with pytest.raises(ValueError):
            Drive(keys=[], **opts)
