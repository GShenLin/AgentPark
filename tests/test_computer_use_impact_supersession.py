"""Regression tests for read-side impact supersession evidence validation."""
from __future__ import annotations

import pytest

from src.computer_use.fast_actor.learning import library
from src.computer_use.fast_actor.learning.archive import Journal, write_record
from src.computer_use.fast_actor.learning.impact_evidence import (
    MAX_PREDICTION_ERROR_MS as CAPTURE_MAX_PREDICTION_ERROR_MS,
)
from src.computer_use.fast_actor.learning.motor_learning import MotorMemory
from src.computer_use.realtime.impact import (
    ImpactEvidence,
    MAX_PREDICTION_ERROR_MS,
    ResponseWindow,
    TimingProposal,
)
from src.computer_use.realtime.move_clock import MoveClock
from src.computer_use.realtime.phase_match import Study, View, superseded_parent_keys
from src.computer_use.realtime.replay_kernel import propose_timing

SINGLE_WINDOW = ResponseWindow(control='mouse_right', companion=None, hold_ms=240, earliest_ms=320, latest_ms=135)
CHORD_WINDOW = ResponseWindow(control='x', companion='v', hold_ms=160, earliest_ms=220, latest_ms=60)


def _key(n: int) -> str:
    return f'{n:032x}'


def _pose(seed: int) -> str:
    return f'{seed % 256:02x}' * 600


def _study(
    index: int,
    *,
    frame: int = 200,
    at_ms: int = 8000,
    anchor: int | None = 180,
    horizon_ms: int = 350,
    window: ResponseWindow | None = SINGLE_WINDOW,
    press_lead_ms: int | None = 120,
    release_lead_ms: int | None = None,
    overlap: bool = False,
    missing_companion: bool = False,
    parent_key: str | None = None,
    predicted_frame: int | None = 175,
    predicted_error_ms: int | None = 40,
    previous_request_ms: int | None = 150,
    finding_override: str | None = None,
) -> Study:
    evidence = ImpactEvidence(
        key=_key(index),
        response=window,
        before=0.9,
        after=0.75,
        reaction_ms=20,
        press_lead_ms=press_lead_ms,
        release_lead_ms=release_lead_ms,
        overlap=overlap,
        missing_companion=missing_companion,
        parent_key=parent_key,
        predicted_frame=predicted_frame,
        predicted_error_ms=predicted_error_ms,
        previous_request_ms=previous_request_ms,
    )
    candidates = (
        [
            View(
                subject=1,
                anchor=anchor,
                lead_ms=horizon_ms,
                span_ms=200,
                poses=_pose(index),
                threshold=0.72,
                margin=0.14,
            )
        ]
        if anchor is not None
        else []
    )
    proposal_data = propose_timing(
        evidence.model_dump(),
        [dict(anchor=anchor, lead_ms=horizon_ms)] if anchor is not None else [],
    )
    if finding_override is not None:
        proposal_data['finding'] = finding_override
    timing = TimingProposal.model_validate(proposal_data)
    return Study(frame=frame, at_ms=at_ms, tested=8, passes=24, candidates=candidates, timing=timing)


def test_shared_prediction_error_threshold_matches_capture():
    assert MAX_PREDICTION_ERROR_MS == 240
    assert MAX_PREDICTION_ERROR_MS == CAPTURE_MAX_PREDICTION_ERROR_MS


@pytest.mark.parametrize(
    'name, child_kwargs, child_refuted',
    [
        ('forecast_after_drop', dict(frame=2339, anchor=2319, predicted_frame=2343, predicted_error_ms=-20, press_lead_ms=-20), False),
        ('forecast_equal_drop', dict(frame=200, anchor=180, predicted_frame=200, predicted_error_ms=0), False),
        ('error_too_positive', dict(predicted_error_ms=MAX_PREDICTION_ERROR_MS + 1), False),
        ('error_too_negative', dict(predicted_error_ms=-(MAX_PREDICTION_ERROR_MS + 1), press_lead_ms=-50), False),
        ('missing_predicted_frame', dict(predicted_frame=None), False),
        ('missing_predicted_error', dict(predicted_error_ms=None), False),
        ('missing_press_lead', dict(press_lead_ms=None), False),
        ('missing_response_plan', dict(window=None, press_lead_ms=None), False),
        ('missing_anchor', dict(anchor=None), False),
        ('self_parent_link', dict(parent_key=_key(2)), False),
        ('refuted_child', dict(predicted_error_ms=18, press_lead_ms=115), True),
        ('incomplete_chord', dict(window=CHORD_WINDOW, missing_companion=True, press_lead_ms=90), False),
        ('confounded_overlap', dict(overlap=True, press_lead_ms=90), False),
        ('confounded_finding_mismatch', dict(finding_override='shared_or_confounded'), False),
        ('incomplete_chord_finding_mismatch', dict(finding_override='incomplete_chord'), False),
    ],
)
def test_invalid_or_refuted_child_does_not_supersede_parent(tmp_path, name, child_kwargs, child_refuted):
    parent = _study(1, frame=100, at_ms=4000, anchor=80, parent_key=None, predicted_frame=None, predicted_error_ms=None)
    defaults = dict(parent_key=_key(1))
    defaults.update(child_kwargs)
    child = _study(2, **defaults)
    studies = (parent, child)
    refuted = frozenset({_key(2)}) if child_refuted else frozenset()

    assert child.superseded_parent(refuted=refuted) is None, name
    assert superseded_parent_keys(studies, refuted=refuted) == frozenset(), name

    clock = MoveClock([])
    clock.refuted_impacts = refuted
    clock._subject_scores(300, 12000, 1, (), studies)
    assert _key(1) in clock.proposals, name
    assert any(t is not None and t.evidence.key == _key(1) for _, t in clock.weak), name

    if not child_refuted and child.timing.anchor_frame is not None:
        assert _key(2) in clock.proposals, name
        assert child.timing.evidence.parent_key == defaults['parent_key']
    elif child_refuted:
        assert _key(2) not in clock.proposals, name

    journal_path = tmp_path / 'learning' / f"{'1' * 64}.json"
    journal = Journal(
        application='1' * 64,
        latest=1,
        plan=None,
        reviews=[],
        references=[],
        impacts=list(studies),
        motor=MotorMemory(refuted_impacts=sorted(refuted)),
    )
    write_record(journal_path, journal)
    before_bytes = journal_path.read_bytes()
    described = library.describe(journal_path, 'learning')
    assert journal_path.read_bytes() == before_bytes

    by_frame = {row['frame']: row for row in described['impact_timings']}
    assert by_frame[parent.frame]['replaced'] is False, name
    assert by_frame[parent.frame]['refuted'] is False, name
    assert by_frame[child.frame]['refuted'] is child_refuted, name
    assert by_frame[child.frame]['evidence']['parent_key'] == defaults['parent_key']


@pytest.mark.parametrize(
    'name, child_kwargs',
    [
        ('valid_chord', dict(window=CHORD_WINDOW, missing_companion=False, overlap=False, press_lead_ms=108, predicted_error_ms=-10)),
        ('valid_fresh_press', dict(press_lead_ms=211, predicted_error_ms=61)),
        ('valid_released_early', dict(press_lead_ms=180, release_lead_ms=50, predicted_error_ms=45)),
        ('valid_late_press_exact_neg_boundary', dict(press_lead_ms=-54, predicted_error_ms=-MAX_PREDICTION_ERROR_MS)),
        ('valid_late_press_zero_lead', dict(press_lead_ms=0, predicted_error_ms=MAX_PREDICTION_ERROR_MS)),
    ],
)
def test_valid_child_supersedes_parent_consistently(tmp_path, name, child_kwargs):
    parent = _study(10, frame=100, at_ms=4000, anchor=80, parent_key=None, predicted_frame=None, predicted_error_ms=None)
    child = _study(11, frame=200, at_ms=8000, anchor=180, parent_key=_key(10), predicted_frame=175, **child_kwargs)
    studies = (parent, child)

    assert child.superseded_parent() == _key(10), name
    assert superseded_parent_keys(studies) == frozenset({_key(10)}), name

    clock = MoveClock([])
    clock._subject_scores(300, 12000, 1, (), studies)
    assert _key(10) not in clock.proposals, name
    assert _key(11) in clock.proposals, name
    assert not any(t is not None and t.evidence.key == _key(10) for _, t in clock.weak), name
    assert any(t is not None and t.evidence.key == _key(11) for _, t in clock.weak), name

    journal_path = tmp_path / 'learning' / f"{'2' * 64}.json"
    journal = Journal(
        application='2' * 64,
        latest=1,
        plan=None,
        reviews=[],
        references=[],
        impacts=list(studies),
    )
    write_record(journal_path, journal)
    described = library.describe(journal_path, 'learning')
    by_frame = {row['frame']: row for row in described['impact_timings']}
    assert by_frame[parent.frame]['replaced'] is True, name
    assert by_frame[child.frame]['replaced'] is False, name


def test_realtime_and_library_agree_across_mixed_chains_and_refutation_updates(tmp_path):
    # Chain 1: p1 <- c1 (valid fresh press) <- g1 (too far: err=500) => p1 replaced, c1 & g1 active.
    p1 = _study(101, frame=101, at_ms=4040, anchor=81, parent_key=None, predicted_frame=None, predicted_error_ms=None)
    c1 = _study(102, frame=202, at_ms=8080, anchor=182, parent_key=_key(101), predicted_frame=175, predicted_error_ms=35, press_lead_ms=95)
    g1 = _study(103, frame=303, at_ms=12120, anchor=283, parent_key=_key(102), predicted_frame=260, predicted_error_ms=500, press_lead_ms=600)

    # Chain 2: p2 <- c2 (valid evidence, but c2 is refuted) => p2 NOT replaced, c2 refuted.
    p2 = _study(104, frame=404, at_ms=16160, anchor=384, parent_key=None, predicted_frame=None, predicted_error_ms=None)
    c2 = _study(105, frame=505, at_ms=20200, anchor=485, parent_key=_key(104), predicted_frame=490, predicted_error_ms=-90, press_lead_ms=-15)

    # Chain 3: p3 <- c3 (valid chord) => p3 replaced, c3 active.
    p3 = _study(106, frame=606, at_ms=24240, anchor=586, parent_key=None, predicted_frame=None, predicted_error_ms=None)
    c3 = _study(
        107, frame=707, at_ms=28280, anchor=687, window=CHORD_WINDOW,
        parent_key=_key(106), predicted_frame=690, predicted_error_ms=12, press_lead_ms=105,
    )

    # Chain 4: p4 <- c4 (incomplete chord) => p4 NOT replaced, c4 still kept independently.
    p4 = _study(108, frame=808, at_ms=32320, anchor=788, parent_key=None, predicted_frame=None, predicted_error_ms=None)
    c4 = _study(
        109, frame=909, at_ms=36360, anchor=889, window=CHORD_WINDOW,
        missing_companion=True, parent_key=_key(108), predicted_frame=895, predicted_error_ms=20, press_lead_ms=110,
    )

    # Unanchored study with timing=None should never break supersession computation in MoveClock.
    unlabeled = Study(frame=1010, at_ms=40400, tested=1, passes=1, candidates=[], timing=None)

    persisted = (p1, c1, g1, p2, c2, p3, c3, p4, c4)
    refuted = frozenset({_key(105)})

    clock = MoveClock([])
    clock._subject_scores(1200, 48000, 1, (), (*persisted, unlabeled))
    # Before c2 is marked refuted, c2 validly supersedes p2.
    assert _key(104) not in clock.proposals and _key(105) in clock.proposals

    # Once c2 is refuted, MoveClock immediately re-evaluates and restores p2 without changing study count.
    clock.refuted_impacts = refuted
    clock._subject_scores(1201, 48040, 1, (), (*persisted, unlabeled))

    journal_path = tmp_path / 'learning' / f"{'3' * 64}.json"
    write_record(
        journal_path,
        Journal(
            application='3' * 64,
            latest=1,
            plan=None,
            reviews=[],
            references=[],
            impacts=list(persisted),
            motor=MotorMemory(refuted_impacts=sorted(refuted)),
        ),
    )
    described = library.describe(journal_path, 'learning')
    by_frame = {row['frame']: row for row in described['impact_timings']}

    for study in persisted:
        key = study.timing.evidence.key
        row = by_frame[study.frame]
        expected_active = not row['refuted'] and not row['replaced']
        assert (key in clock.proposals) == expected_active

    assert set(clock.proposals) == {_key(102), _key(103), _key(104), _key(107), _key(108), _key(109)}
    assert {s.timing.evidence.key for s in persisted if by_frame[s.frame]['replaced']} == {_key(101), _key(106)}
