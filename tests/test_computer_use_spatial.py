import base64

import cv2
import numpy as np
import pytest

from src.computer_use.contracts import ComputerUseError
from src.computer_use.fast_actor.live_memory import LiveMemory, Scene
from src.computer_use.fast_actor.spatial import MapObservation


def encoded(image):
    return base64.b64encode(cv2.imencode('.jpg', image)[1]).decode()


def test_bearings_use_only_the_current_heading_and_registered_destination():
    source = np.random.default_rng(135).integers(0, 256, (420, 600), np.uint8)
    bank = LiveMemory().maps(Scene('test', (1,), (), frozenset()))
    pos = dict(surface='route', marker=dict(x=250, y=200))
    east, north = dict(x=450, y=200), dict(x=250, y=182)
    event = bank.observe(MapObservation(**pos, heading_tip=north, destination=east), encoded(source))
    assert event['from_heading_clockwise_deg'] == 90
    moved = cv2.warpAffine(source, np.float32([[1, 0, -90], [0, 1, -110]]), (600, 420))
    south = dict(x=250, y=212)
    event = bank.observe(MapObservation(**pos, heading_tip=south), encoded(moved))
    assert event['destination_projected']
    assert event['from_heading_clockwise_deg'] == pytest.approx(-135, abs=1)
    assert 'from_heading_clockwise_deg' not in bank.observe(MapObservation(**pos), encoded(moved))
    at_goal = MapObservation(**pos, heading_tip=north, destination=pos['marker'])
    assert 'from_heading_clockwise_deg' not in bank.observe(at_goal, encoded(moved))
    with pytest.raises(ValueError, match='distinct'):
        MapObservation(**pos, heading_tip=pos['marker'])
    with pytest.raises(ComputerUseError, match='outside'):
        bank.observe(MapObservation(**pos, heading_tip=dict(x=900, y=0)), encoded(source))


def test_labelled_landmarks_survive_a_different_target_but_not_an_unmatched_map():
    rng = np.random.default_rng(887)
    source = rng.integers(0, 256, (420, 600), np.uint8)
    bank = LiveMemory().maps(Scene('test', (1,), (), frozenset()))
    pos = dict(surface='route', marker=dict(x=250, y=200))
    first = MapObservation(**pos, marker_label='start', destination_label='exit', destination=dict(x=450, y=200))
    bank.observe(first, encoded(source))
    moved = cv2.warpAffine(source, np.float32([[1, 0, -90], [0, 1, -12]]), (600, 420))
    another = MapObservation(**pos, destination=dict(x=160, y=188), marker_label='fork')
    result = bank.observe(another, encoded(moved))
    assert result['previous_destination_xy'] == pytest.approx([110, -12], abs=2)
    assert result['to_destination_xy'] == [-90, -12]
    assert result['landmarks_xy']['exit'] == result['previous_destination_xy']
    assert result['landmarks_xy']['start'] == pytest.approx([-90, -12], abs=2)
    assert result['landmarks_xy']['fork'] == [0, 0]
    assert [v['place'] for v in result['visits']] == ['start', 'fork']
    assert result['visits'][0]['distance_px'] == pytest.approx(0, abs=2)
    assert result['visits'][1]['distance_px'] == pytest.approx(90.8, abs=.1)
    result['landmarks_xy'].clear()
    assert 'exit' in bank.latest()['landmarks_xy']
    other = encoded(rng.integers(0, 256, source.shape, np.uint8))
    assert 'landmarks_xy' not in bank.observe(MapObservation(**pos), other)
    assert 'visits' not in bank.latest()
    with pytest.raises(ValueError, match='requires'):
        MapObservation(**pos, destination_label='gate')


def test_register_scroll_translation_rotation_landmark_and_repeated_view():
    source = np.random.default_rng(1).integers(0, 256, (600, 800), np.uint8)
    prev = encoded(source)
    matrix = cv2.getRotationMatrix2D((400, 300), 8, 1.)
    matrix[:, 2] += (70, -60)
    rotated = encoded(cv2.warpAffine(source, matrix, (800, 600)))
    memory = LiveMemory()
    scene = Scene('owner', (7, 1), (), frozenset())
    bank = memory.maps(scene)
    position = MapObservation(surface='A', marker=dict(x=400, y=300))
    first = MapObservation(**position.model_dump(exclude_none=True), destination=dict(x=560, y=300))
    assert bank.observe(first, prev)['to_destination_xy'] == [160, 0]
    event = memory.maps(scene).observe(position, rotated)
    assert event['status'] == 'aligned'
    assert event['moved_xy'] == pytest.approx([-70, 60], abs=2)
    assert event['to_destination_xy'] == pytest.approx([228, -82], abs=2)
    assert event['visits'][0]['relative_xy'] == pytest.approx([70, -60], abs=2)
    assert event['visits'][0]['distance_px'] == pytest.approx(160, abs=2)
    assert event['destination_projected']
    assert bank.observe(position, rotated)['moved_xy'] == [0, 0]
    cleared = position.model_copy(update={'clear_destination': True})
    assert 'to_destination_xy' not in bank.observe(cleared, rotated)
    assert all('distance_px' not in stop for stop in bank.latest()['visits'])
    assert 'to_destination_xy' not in bank.observe(position, rotated)
    with pytest.raises(ValueError):
        MapObservation(**first.model_dump(exclude={'clear_destination'}), clear_destination=True)
    assert memory.maps(Scene('other', (7, 1), (), frozenset())).latest() is None
    assert memory.maps(scene).latest() is None


def test_never_report_motion_from_blank_unrelated_or_out_of_bounds_view():
    scene = Scene('owner', (7, 1), (), frozenset())
    bank = LiveMemory().maps(scene)
    position = MapObservation(surface='A', marker=dict(x=240, y=170))
    blank = encoded(np.zeros((350, 540), np.uint8))
    assert bank.observe(position, blank)['status'] == 'insufficient_features'
    rng = np.random.default_rng(2)
    for status in ['first_view', 'unmatched']:
        out = bank.observe(position, encoded(rng.integers(0, 256, (350, 540), np.uint8)))
        assert out['status'] == status and 'moved_xy' not in out
    with pytest.raises(ComputerUseError, match='outside'):
        bank.observe(MapObservation(surface='A', marker=dict(x=550, y=175)), blank)


def test_static_toolbars_and_cursor_cannot_outvote_translated_map():
    rng = np.random.default_rng(31)
    pixels = rng.integers(90, 127, (600, 920), np.uint8)
    moved = cv2.warpAffine(pixels, np.float32([[1, 0, 205], [0, 1, 65]]), (920, 600))
    position = MapObservation(surface='A', marker=dict(x=460, y=300))
    overlays = rng.integers(0, 255, pixels.shape, np.uint8)
    other = rng.integers(90, 127, pixels.shape, np.uint8)
    for image in (pixels, moved, other):
        image[0:48, 20:865] = overlays[0:48, 20:865]
        image[-48:, 80:910] = overlays[-48:, 80:910]
        image[272:326, 431:489] = overlays[272:326, 431:489]
    bank = LiveMemory().maps(Scene('owner', (7, 1), (), frozenset()))
    bank.observe(position, encoded(pixels))
    event = bank.observe(position, encoded(moved))
    assert event['status'] == 'aligned'
    assert event['moved_xy'] == pytest.approx([-205, -65], abs=2)
    assert bank.observe(position, encoded(other))['status'] == 'unmatched'


def test_destination_identity_follows_projection_and_motion_uses_one_goal():
    base = np.random.default_rng(251).integers(0, 256, (420, 600), np.uint8)
    scene = Scene('owner', (7, 1), (), frozenset())
    bank = LiveMemory().maps(scene)
    def observe(x, **extra):
        return bank.observe(MapObservation(surface='zone', marker=dict(x=x, y=180), **extra), encoded(base))
    first = observe(140, destination_label='chest', destination=dict(x=150, y=180), marker_label='arch')
    assert first['destination_label'] == 'chest' and 'approach' not in first
    change = observe(210, destination_label='gate', destination=dict(x=510, y=180), marker_label='dock')
    assert change['previous_destination_label'] == 'chest' and change['destination_shift_px'] == 360
    assert change['approach']['change_px'] == -70
    assert change['approach']['to'] == 'gate'
    back = observe(180)
    assert back['destination_projected'] and back['destination_label'] == 'gate'
    assert back['approach']['closest_earlier'] == dict(visit=2, label='dock', distance_px=300, relative_xy=[30, 0])
    assert back['approach']['change_px'] == 30
    for after in (observe(240, clear_destination=True), observe(260)):
        assert 'destination_label' not in after and 'approach' not in after
        assert 'gate' in after['landmarks_xy']
