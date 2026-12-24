"""Local terrain has no authority over movement. Its output is evidence for a fresh review."""
import base64
from types import SimpleNamespace

import cv2
import numpy as np
import pytest

from src.computer_use.contracts import ComputerUseError
from src.computer_use.fast_actor.terrain import TerrainGuide, terrain_evidence
from src.computer_use.realtime.model_assets import TERRAIN_DEPTH
from src.computer_use.realtime.directions import Directions

SIZE = (1280, 720)


def ground():
    return np.full((128, 128), 6), np.tile(np.linspace(0, 1, 128, dtype=np.float32)[:, None], (1, 128))


def test_stairs_with_foreground_avatar_are_not_a_solid_wall():
    labels, depth = ground()
    labels[:75] = 53
    labels[45:, 45:65] = 12
    depth[45:, 45:65] = 1.
    result = terrain_evidence(labels, depth, SIZE)
    assert len(result.corridors) == 2 and all(c.stairs for c in result.corridors)
    assert not result.near_solids
    assert result.corridors[0].right < 450 and result.corridors[1].left > 650


def test_separate_visible_ground_behind_barrier_and_stairs_to_one_side():
    labels, depth = ground()
    labels[68:96, 42:] = 32
    depth[68:96, 42:] = .94
    labels[:65, :42] = 53
    result = terrain_evidence(labels, depth, SIZE)
    assert len(result.corridors) == 1 and result.corridors[0].right < SIZE[0]//2
    assert 'right' in result.near_solids
    assert 'retreat' in result.guidance(True)
    labels[68:96, :] = 32
    assert not terrain_evidence(labels, depth, SIZE).corridors


def test_depth_jump_blocks_false_continuity_and_flat_or_invalid_depth_abstains():
    labels, depth = ground()
    depth[:98] *= .1
    assert not terrain_evidence(labels, depth, SIZE).corridors
    assert not terrain_evidence(labels, depth*0, SIZE).guidance(False)
    depth[1, 1] = np.nan
    with pytest.raises(ComputerUseError):
        terrain_evidence(labels, depth, SIZE)


def test_lateral_ground_is_a_view_hint_not_a_route_through_a_ledge():
    labels, depth = ground()
    labels[:, :] = 0
    depth[:, :94] = .95
    labels[82:97, 94:] = 6
    terrain = terrain_evidence(labels, depth, SIZE)
    assert terrain.side_ground == ('right',) and not terrain.corridors
    assert 'low end' in terrain.guidance(True)
    mirror = terrain_evidence(labels[:, ::-1], depth[:, ::-1], SIZE)
    assert mirror.side_ground == ('left',) and not mirror.corridors
    depth[:, 94:] = .4
    assert not terrain_evidence(labels, depth, SIZE).side_ground


def test_receding_masonry_does_not_trigger_the_near_wall_hint():
    labels, depth = ground()
    labels[:] = 0
    assert not terrain_evidence(labels, depth, SIZE).near_solids
    depth[55:123] = .91
    assert 'center' in terrain_evidence(labels, depth, SIZE).near_solids


def test_off_axis_transition_is_not_promoted_to_a_walkable_connection():
    labels, depth = ground()
    labels[:80, 75:115] = 53
    labels[80:96] = 32
    depth[80:96] = .90
    result = terrain_evidence(labels, depth, SIZE)
    assert not result.corridors and result.transitions == ((750, 0, 400, 450),)
    assert 'OFF CENTER' in result.guidance(False)
    labels[:, :] = 6
    labels[50:77, 30:95] = 59
    assert 'OFF CENTER' not in terrain_evidence(labels, depth, SIZE).guidance(False)


def test_stationary_peripheral_turn_waits_for_observed_alignment_only_once():
    from src.computer_use.realtime.drive_contracts import Drive, DriveMatch
    from src.computer_use.realtime.policy import Box, Signal, Tuning
    from tests.test_computer_use_live_cadence import scheduler_fixture

    writer, edges, _ = scheduler_fixture()
    writer.device.relative = lambda *a: None
    writer.pending = 1, Drive(view='track', travel=True, keys=['w'],
                              target=Box(x=35, y=30, width=30, height=30))

    def step(t, offset, coast=False):
        writer.clock = lambda: t
        match = DriveMatch(score=1., x=0, y=0, scale=1., anchor_score=1., generation=1,
                           offset=offset, box_norm=((1+offset)/2-.05, .4, .1, .2), coasting=coast)
        signal = Signal(revision=1, seq=round(t*1000), captured=t, arrived=t, since=1., streak=2,
                        match=match, controls=())
        writer.tick(signal, 1, Tuning(), lambda: False)

    step(1., -.78)
    step(1.05, -.48)
    step(1.10, -.2, True)
    assert not edges and not writer._arrived
    step(1.15, -.2)
    step(1.20, -.78)
    assert edges == [('w', True)]


def test_optional_model_pair_integrity(tmp_path, monkeypatch):
    monkeypatch.setenv('AGENTPARK_COMPUTER_USE_MODEL_DIR', str(tmp_path))
    assert TerrainGuide.installed() is None
    (tmp_path / TERRAIN_DEPTH.filename).write_bytes(b'incomplete')
    with pytest.raises(ComputerUseError):
        TerrainGuide.installed()


def test_review_uses_actual_viewport_and_reports_frame_and_near_barrier():
    labels, depth = ground()
    labels[65:110] = 0
    depth[65:110] = .82
    def predict(bgr):
        assert bgr.shape == (720, 1280, 3)
        return terrain_evidence(labels, depth, SIZE)
    guide = TerrainGuide(SimpleNamespace(predict=predict))
    jpeg = cv2.imencode('.jpg', np.zeros((720, 1280, 3), dtype=np.uint8))[1]
    bindings = dict(directions=Directions('i', 'k', 'j', 'l'), controls=['i', 'l'])
    prompt = guide.review(52, ('current', 'image/jpeg', base64.b64encode(jpeg)),
                          {'travel': 'stopped_on_stillness'}, **bindings)
    assert "{'right': 'l'}" in prompt and 'strafe' in prompt
    assert 'retreat' in prompt and 'center' in prompt
    assert guide.reviews[0]['frame'] == 52 and not guide.reviews[0]['passages']
    guide.review(53, ('current', 'image/jpeg', base64.b64encode(jpeg)), {'travel': 'arrived'}, **bindings)
    assert guide.reviews[1]['cached'] and not guide.reviews[1]['stopped']
    guide.review(54, ('current', 'image/jpeg', base64.b64encode(cv2.imencode(
        '.jpg', np.ones((720, 1280, 3), dtype=np.uint8))[1])), {}, **bindings)
    assert not guide.reviews[2]['cached']
    with pytest.raises(ComputerUseError):
        guide.review(53, ('bad', 'image/jpeg', ''), {}, **bindings)
