"""Grounded waypoint observations are transient visual evidence, never route commands."""
import base64

import cv2
import numpy as np
import pytest
from pydantic import ValidationError

from src.computer_use.fast_actor.learning.mission_evidence import MissionEvidence, TrackedObjective
from src.computer_use.fast_actor.learning.waypoint import RangeLabel, Waypoint


GLYPH = np.random.default_rng(772).integers(0, 255, size=(12, 12), dtype=np.uint8)


def scene(*positions, seed=40):
    screen = np.random.default_rng(seed).integers(0, 75, size=(100, 200), dtype=np.uint8)
    for left in positions:
        screen[20:32, left:left+12] = GLYPH
    ok, data = cv2.imencode('.png', screen)
    assert ok
    return base64.b64encode(data).decode('ascii')


def sighting(left, same_as=None, digits=None, unit=None, arrow=None):
    return Waypoint(icon='hollow flag', arrow=arrow, same_as=same_as,
                    symbol=dict(left=5*left, right=5*(left+12), top=200, bottom=320),
                    distance=RangeLabel(digits=digits, unit=unit) if digits else None)


def record(facts, index, reading=None, frame=None, objective=None):
    facts.record(dict(after=index, place='road', effect='view_only', evidence='turn', credited=False),
                 objective, waypoint=reading, viewport=frame)


def test_requires_independent_localization_and_abstains_on_duplicate_or_absent_icon():
    facts = MissionEvidence(None)
    record(facts, 1, sighting(40), scene(40))
    assert facts.locate(scene(90), 2) is None
    record(facts, 2, sighting(70, 1), scene(70, seed=41))
    position = facts.locate(scene(130, seed=42), 3)
    assert position['xy_thousandths'] == [680, 260] and position['exemplar'] == 1
    assert facts.locate(scene(20, 128), 4) is None
    assert facts.locate(scene(seed=43), 5) is None
    assert not facts.snapshot().revision and not any(e['credited'] for e in facts.snapshot().outcomes)


def test_arrow_and_camera_shifts_cannot_invent_distance_or_join_different_targets():
    facts = MissionEvidence(None)
    record(facts, 1, sighting(20, digits='235'))
    assert facts.waypoint_reference() == dict(observed_at=1, icon='hollow flag')
    record(facts, 2, sighting(160, 1, arrow='right'))
    record(facts, 3)
    assert not facts.snapshot().waypoint['visible_at_last_review']
    assert 'distance' not in facts.snapshot().waypoint['readings'][-1]
    record(facts, 4, sighting(60, 2, '197'))
    row = facts.snapshot().waypoint['readings'][-1]
    assert row['delta'] == -38 and row['compared_to'] == 1
    record(facts, 5, sighting(32, 4, '130', 'm'))
    assert 'delta' not in facts.snapshot().waypoint['readings'][-1]
    record(facts, 6, sighting(110, 1, '27', 'm'))
    row, = facts.snapshot().waypoint['readings']
    assert 'delta' not in row
    record(facts, 7, objective=TrackedObjective(title='new', step='depart', marker='star'))
    assert facts.snapshot().waypoint is None
    with pytest.raises(ValidationError):
        RangeLabel(digits='look left', unit=None)


def test_unconfirmed_geometry_and_unreadable_data_do_not_yield_matches():
    facts = MissionEvidence(None)
    record(facts, 1, sighting(40), scene(40))
    record(facts, 2, sighting(10, 1), scene(160))
    assert facts.locate(scene(150), 3) is None
    with pytest.raises(ValueError, match='Unreadable'):
        record(facts, 4, sighting(130, 2), 'AQID')


def test_live_visual_review_contracts_have_no_siblings_next_to_strict_references():
    from src.computer_use.fast_actor.learning.bindings import ControlReview
    from src.computer_use.fast_actor.learning.navigation import ResearchCourse
    from src.computer_use.fast_actor.learning.study import Labels

    def verify(node):
        if isinstance(node, list):
            for child in node:
                verify(child)
        if isinstance(node, dict):
            if '$ref' in node:
                assert set(node) == {'$ref'}
            if node.get('type') == 'object':
                assert node['additionalProperties'] is False
                assert set(node.get('required', [])) == set(node['properties'])
            for child in node.values():
                verify(child)

    for model in (ControlReview, Labels, ResearchCourse):
        verify(model.model_json_schema())
