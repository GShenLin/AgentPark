from threading import Lock
from types import SimpleNamespace

import numpy as np
import pytest

from src.computer_use.fast_actor.live import Decision
from src.computer_use.contracts import ComputerUseError
from src.computer_use.realtime.color_cues import ColorCue, ColorOnsets
from src.computer_use.realtime.drive import Drive
from src.computer_use.realtime.drive_vision import DriveDetector, PreparedTarget
from tests.test_computer_use_live import game, live, run_actor


def bar(initial=True):
    return ColorCue(region=dict(x=2, y=2, width=24, height=16), hue=0, pattern='left_bar',
                    tolerance=180, min_saturation=0, min_value=170, control='a',
                    confirmations=3, below=.5, on_visible_below=initial)


def test_visible_low_requires_consecutive_nonzero_fill_and_preserves_state_on_new_motion():
    full = np.full((22, 30, 3), 210, dtype=np.uint8)
    low = full.copy()
    low[:, 10:] = 0
    hidden = np.zeros_like(full)
    baseline = ColorOnsets([bar(False)], 1.)
    assert all(baseline.observe(low) is None for _ in range(6))
    sensor = ColorOnsets([bar()], 1.)
    assert all(sensor.observe(frame) is None for frame in (low, low, hidden, low, low))
    with pytest.raises(ValueError):
        ColorCue(region=bar().region, hue=0, control='a', rise=.1, on_visible_below=True)
    state = SimpleNamespace(reference=(1, PreparedTarget(None, 0, cues=sensor)), lock=Lock(),
                            _survey_epoch=0, _pan_dx=0)
    DriveDetector.publish(state, 2, PreparedTarget(None, 0, cues=ColorOnsets([bar()], 1.)))
    current = state.reference[1].cues
    assert current is sensor and current.observe(low) == 0
    assert all(current.observe(low) is None for _ in range(6))
    assert all(current.observe(full) is None for _ in range(3))
    assert [current.observe(low) for _ in range(3)] == [None, None, 0]
    DriveDetector.publish(state, 3, PreparedTarget(None, 0, cues=baseline))
    assert state.reference[1].cues is baseline


def test_actor_reserves_and_clears_reactions_in_one_run(game, monkeypatch):
    service, device = game
    device.relative = lambda x, y: None
    published = []
    previous = DriveDetector.prepare

    def prepare(self, frame, drive, *, catalog=None):
        published.append(drive.cues)
        return previous(self, frame, drive, catalog=catalog)

    monkeypatch.setattr(DriveDetector, 'prepare', prepare)
    steps = iter([
        Decision(kind='drive', summary='arm', reserve_cues=True, drive=Drive(view='pan', keys=[], cues=[bar()])),
        Decision(kind='drive', summary='turn', drive=Drive(view='pan', keys=[], yaw=60, pan_ms=40)),
        Decision(kind='drive', summary='clear', reserve_cues=True, drive=Drive(view='pan', keys=[])),
        Decision(kind='drive', summary='observe', drive=Drive(view='pan', keys=[])),
        Decision(kind='done', summary='done')])
    prompts = []

    def decide(**kwargs):
        prompts.append('reserved_cues' in kwargs['prompt_text'])
        return next(steps)

    result = run_actor(service, SimpleNamespace(decide_live=decide), budget=5, gameplay=live(service))
    assert result.status == 'completed', result
    assert published == [[bar()], [bar()], [], []]
    assert prompts == [False, True, True, False, False]


def test_secondary_marker_gates_each_confirmation_and_requires_authorized_region():
    marker = dict(region=dict(x=2, y=20, width=24, height=12), hue=120, min_fraction=.5)
    rule = ColorCue.model_validate({**bar().model_dump(), 'requires': marker})
    scope = SimpleNamespace(controls=['a'], area=SimpleNamespace(width=28, height=25))
    with pytest.raises(ComputerUseError):
        Drive(view='pan', keys=[], cues=[rule]).authorize(scope)
    sensor = ColorOnsets([rule], 1.)
    background = np.zeros((40, 40, 3), np.uint8)
    background[2:18, 2:8] = 225
    assert all(sensor.observe(background) is None for _ in range(10))
    assert sensor.levels == {}
    observed = background.copy()
    observed[20:32, 2:26, 1] = 220
    for frame in (observed, observed, background, observed, observed):
        assert sensor.observe(frame) is None
    assert sensor.observe(observed) == 0
