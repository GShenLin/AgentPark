"""Regressions for pruning invalidated in-flight impact peaks and staged proposals on candidate updates."""
from __future__ import annotations

from types import SimpleNamespace as NS

import numpy as np
import pytest

from src.computer_use.fast_actor.learning.move_retrieval import MoveRetrieval
from src.computer_use.realtime.impact import ImpactEvidence, ResponseWindow, TimingProposal
from src.computer_use.realtime.move_clock import Move, MoveClock
from src.computer_use.realtime.phase_match import NamedView, Study, View
from src.computer_use.realtime.replay_kernel import propose_timing

FRAME = np.zeros((28, 48, 3), np.uint8)
SINGLE_WINDOW = ResponseWindow(control='x', companion=None, earliest_ms=180, latest_ms=50, hold_ms=200)
CHORD_WINDOW = ResponseWindow(control='x', companion='v', earliest_ms=180, latest_ms=50, hold_ms=200)


def _descriptors(seed: int = 1337, count: int = 4) -> list[bytes]:
    rng = np.random.default_rng(seed)
    return [rng.bytes(600) for _ in range(count)]


def _study(
    pose: bytes,
    number: int,
    *,
    parent: str | None = None,
    err: int | None = 40,
    predicted_frame: int | None = 15,
    window: ResponseWindow = SINGLE_WINDOW,
    overlap: bool = False,
    missing_companion: bool = False,
) -> Study:
    evidence = ImpactEvidence(
        key=str(number) * 32,
        response=window,
        before=0.8,
        after=0.6,
        reaction_ms=20,
        press_lead_ms=100,
        overlap=overlap,
        missing_companion=missing_companion,
        parent_key=parent,
        predicted_frame=predicted_frame if parent else None,
        predicted_error_ms=err if parent else None,
        previous_request_ms=120 if parent else None,
    )
    view = View(subject=1, anchor=12, lead_ms=300, span_ms=120, poses=pose.hex(), threshold=0.95, margin=0.10)
    timing = TimingProposal.model_validate(propose_timing(evidence.model_dump(), [view.model_dump()]))
    return Study(frame=20, at_ms=640, tested=10, passes=5, candidates=[view], timing=timing)


def _feed_peak(clock: MoveClock, subjects_by_step, scope, *, start_frame: int = 100, start_ms: int = 1000):
    for i in range(3):
        out = clock.observe(start_frame + i, start_ms + i * 60, 1, FRAME, subjects_by_step(i), scope)
        assert out is None


@pytest.mark.parametrize('change', ['replaced', 'refuted'])
def test_invalidated_pending_peak_never_confirms_throttles_or_sets_cooldown(change):
    a, b, _c, _d = _descriptors()
    parent = _study(a, 1)
    pk = parent.timing.evidence.key
    valid_child = _study(b, 2, parent=pk)

    clock = MoveClock([])
    scope = (parent,)
    subjects = lambda i: [NS(number=13, views=a[200 * i:200 * i + 200] if i <= 2 else bytes(200), phase='observed')]
    _feed_peak(clock, subjects, scope)
    assert pk in clock.peaks

    if change == 'replaced':
        scope = (parent, valid_child)
    else:
        clock.refuted_impacts = frozenset({pk})

    out = clock.observe(103, 1180, 1, FRAME, subjects(3), scope)
    assert out is None
    assert pk not in clock.proposals
    assert pk not in clock.peaks
    assert pk not in clock.cooldown
    assert clock.next_probe == 0
    assert clock.phases.describe(1180, subjects(3)) == []
    assert list(clock.phases.seen) == []


@pytest.mark.parametrize(
    'name, child_builder, child_refuted',
    [
        ('out_of_window', lambda b, pk: _study(b, 2, parent=pk, err=241), False),
        ('forecast_after_drop', lambda b, pk: _study(b, 2, parent=pk, predicted_frame=21, err=-20), False),
        ('incomplete_chord', lambda b, pk: _study(b, 2, parent=pk, window=CHORD_WINDOW, missing_companion=True), False),
        ('confounded_overlap', lambda b, pk: _study(b, 2, parent=pk, overlap=True), False),
        ('refuted_child', lambda b, pk: _study(b, 2, parent=pk, err=30), True),
    ],
)
def test_invalid_replacement_child_never_clears_parent_peak_or_stage(name, child_builder, child_refuted):
    a, b, _c, _d = _descriptors()
    parent = _study(a, 1)
    pk = parent.timing.evidence.key
    invalid_child = child_builder(b, pk)

    # Pending peak preserved when invalid child arrives.
    clock_pending = MoveClock([])
    subjects = lambda i: [NS(number=13, views=a[200 * i:200 * i + 200] if i <= 2 else bytes(200), phase='observed')]
    _feed_peak(clock_pending, subjects, (parent,))
    assert pk in clock_pending.peaks
    if child_refuted:
        clock_pending.refuted_impacts = frozenset({invalid_child.timing.evidence.key})
    out = clock_pending.observe(103, 1180, 1, FRAME, subjects(3), (parent, invalid_child))
    assert out is not None and out.impact_key == pk, name
    assert pk in clock_pending.proposals, name
    desc_pending = clock_pending.phases.describe(1180, subjects(3))
    assert len(desc_pending) == 1 and 'prior_drop_experiment' in desc_pending[0], name

    # Already-displayed stage proposal also preserved when invalid child arrives.
    clock_display = MoveClock([])
    _feed_peak(clock_display, subjects, (parent,))
    assert clock_display.observe(103, 1180, 1, FRAME, subjects(3), (parent,)).impact_key == pk
    if child_refuted:
        clock_display.refuted_impacts = frozenset({invalid_child.timing.evidence.key})
    assert clock_display.observe(104, 1240, 1, FRAME, subjects(4), (parent, invalid_child)) is None
    desc_display = clock_display.phases.describe(1240, subjects(4))
    assert len(desc_display) == 1 and 'prior_drop_experiment' in desc_display[0], name


@pytest.mark.parametrize('change', ['same', 'out_of_window', 'replaced', 'refuted'])
def test_invalidated_peak_no_longer_ties_and_suppresses_independent_candidate(change):
    a, b, c, _d = _descriptors()
    parent = _study(a, 1)
    pk = parent.timing.evidence.key
    independent = _study(c, 3)
    k3 = independent.timing.evidence.key
    valid_child = _study(b, 2, parent=pk)
    invalid_child = _study(b, 2, parent=pk, err=241)

    clock = MoveClock([])
    scope = (parent, independent)
    subjects = lambda i: [
        NS(number=13, views=a[200 * i:200 * i + 200] if i <= 2 else bytes(200), phase='observed'),
        NS(number=14, views=c[200 * i:200 * i + 200] if i <= 2 else bytes(200), phase='observed'),
    ]
    _feed_peak(clock, subjects, scope)
    assert pk in clock.peaks and k3 in clock.peaks

    if change == 'replaced':
        scope = (parent, independent, valid_child)
    elif change == 'out_of_window':
        scope = (parent, independent, invalid_child)
    elif change == 'refuted':
        clock.refuted_impacts = frozenset({pk})

    out = clock.observe(103, 1180, 1, FRAME, subjects(3), scope)
    if change in ('replaced', 'refuted'):
        assert out is not None and out.impact_key == k3
        assert clock.next_probe == 5520
        desc = clock.phases.describe(1180, subjects(3))
        assert [row['subject'] for row in desc] == [14]
        assert 'prior_drop_experiment' in desc[0]
    else:
        assert out is None
        assert clock.next_probe == 0
        assert clock.phases.describe(1180, subjects(3)) == []


def test_invalidated_peak_does_not_suppress_equal_score_named_move():
    a, b, c, _d = _descriptors()
    parent = _study(a, 1)
    pk = parent.timing.evidence.key
    valid_child = _study(b, 2, parent=pk)
    named_view = NamedView(
        subject=1, anchor=12, lead_ms=300, span_ms=120, poses=c.hex(), threshold=0.95, margin=0.10, source='clip-1',
    )
    named_move = Move(number=7, name='slash', prefixes=[], views=[named_view])

    clock = MoveClock([named_move])
    subjects = lambda i: [
        NS(number=13, views=a[200 * i:200 * i + 200] if i <= 2 else bytes(200), phase='observed'),
        NS(number=14, views=c[200 * i:200 * i + 200] if i <= 2 else bytes(200), phase='observed'),
    ]
    _feed_peak(clock, subjects, (parent,))
    assert pk in clock.peaks and 7 in clock.peaks

    out = clock.observe(103, 1180, 1, FRAME, subjects(3), (parent, valid_child))
    assert out is not None and out.move == 7 and out.impact_key is None
    assert pk not in clock.cooldown and 7 in clock.cooldown


@pytest.mark.parametrize('change', ['replaced', 'refuted'])
@pytest.mark.parametrize('via_refresh', [False, True])
def test_displayed_stage_pruning_preserves_independent_named_observed_history_and_cooldown(change, via_refresh):
    a, b, c, d = _descriptors()
    parent = _study(a, 1)
    pk = parent.timing.evidence.key
    valid_child = _study(b, 2, parent=pk)
    independent = _study(c, 3)
    k3 = independent.timing.evidence.key
    named_view = NamedView(
        subject=1, anchor=12, lead_ms=300, span_ms=120, poses=d.hex(), threshold=0.95, margin=0.10, source='clip-2',
    )
    named_move = Move(number=7, name='thrust', prefixes=[], views=[named_view])

    retrieval = MoveRetrieval([named_move])
    clock = retrieval.clock
    scope = (parent, independent)
    subjects_all = lambda i: [
        NS(number=13, views=a[200 * i:200 * i + 200] if i <= 2 else bytes(200), phase='observed'),
        NS(number=14, views=bytes(200), phase='observed'),
        NS(number=15, views=bytes(200), phase='observed'),
        NS(number=16, views=bytes(200), phase='observed'),
    ]
    _feed_peak(clock, subjects_all, scope)
    confirmed = clock.observe(103, 1180, 1, FRAME, subjects_all(3), scope)
    assert confirmed is not None and confirmed.impact_key == pk

    # Coexisting active stages on other subjects: independent impact (14), named move (15), observation-only (16).
    clock.phases.mark(14, 1180, 1480, None, proposal=independent.timing)
    clock.phases.mark(15, 1180, 1500, 7)
    clock.phases.mark(16, 1180, 1520, None)
    clock.cooldown[99] = 2000
    seen_before = list(clock.phases.seen)
    prior_clock = clock

    if via_refresh:
        retrieval.refresh([named_move])
        clock = retrieval.clock

    if change == 'replaced':
        scope = (parent, independent, valid_child)
    else:
        clock.refuted_impacts = frozenset({pk})

    out = clock.observe(104, 1240, 1, FRAME, subjects_all(4), scope)
    assert out is None

    desc = {row['subject']: row for row in clock.phases.describe(1240, subjects_all(4))}
    assert 13 not in desc
    assert 14 in desc and 'prior_drop_experiment' in desc[14]
    assert 15 in desc and desc[15]['move'] == 7 and 'prior_drop_experiment' not in desc[15]
    assert 16 in desc and desc[16]['move'] is None and 'prior_drop_experiment' not in desc[16]

    # Existing real cooldowns, probe throttle, and historical events are preserved (never globally cleared).
    assert clock.cooldown[pk] == 1420
    assert clock.cooldown[99] == 2000
    assert clock.next_probe == 5520
    if not via_refresh:
        assert list(clock.phases.seen) == seen_before
    else:
        assert list(prior_clock.phases.seen) == seen_before
        assert 13 in prior_clock.phases.proposals and 13 in prior_clock.phases.stage


def test_unchanged_studies_do_not_rebuild_phase_table_and_empty_studies_prune_stale():
    a, b, _c, _d = _descriptors()
    parent = _study(a, 1)
    pk = parent.timing.evidence.key
    valid_child = _study(b, 2, parent=pk)

    clock = MoveClock([])
    installs = 0
    real_install = clock.phases.install

    def _counting_install(templates):
        nonlocal installs
        installs += 1
        return real_install(templates)

    clock.phases.install = _counting_install
    subjects = lambda i: [NS(number=13, views=a[200 * i:200 * i + 200] if i <= 2 else bytes(200), phase='observed')]

    for i in range(3):
        assert clock.observe(100 + i, 1000 + i * 60, 1, FRAME, subjects(i), (parent,)) is None
    assert installs == 1
    assert pk in clock.peaks

    # Candidate update triggers exactly one refresh and prunes stale peak.
    assert clock.observe(103, 1180, 1, FRAME, subjects(3), (parent, valid_child)) is None
    assert installs == 2
    assert pk not in clock.peaks

    # Subsequent unchanged frames must not reinstall.
    assert clock.observe(104, 1240, 1, FRAME, subjects(4), (parent, valid_child)) is None
    assert installs == 2

    # Transitioning to empty studies still prunes a staged proposal without leaving stale display state.
    clock2 = MoveClock([])
    _feed_peak(clock2, subjects, (parent,))
    assert clock2.observe(103, 1180, 1, FRAME, subjects(3), (parent,)).impact_key == pk
    assert 13 in clock2.phases.proposals
    assert clock2.observe(104, 1240, 1, FRAME, subjects(4), ()) is None
    assert clock2.phases.proposals == {}
    assert clock2.phases.describe(1240, subjects(4)) == []


def test_middle_element_swap_and_mutable_list_mutation_invalidate_cached_snapshot():
    a, b, c, d = _descriptors()
    parent = _study(a, 1)
    pk = parent.timing.evidence.key
    valid_child = _study(b, 2, parent=pk)
    independent = _study(c, 3)
    spare = _study(d, 4)

    subjects = lambda i: [NS(number=13, views=a[200 * i:200 * i + 200] if i <= 2 else bytes(200), phase='observed')]

    # Case 1: Tuple swap with identical length and identical first/last studies.
    before = (parent, spare, independent)
    after = (parent, valid_child, independent)
    clock = MoveClock([])
    _feed_peak(clock, subjects, before)
    assert pk in clock.peaks
    out = clock.observe(103, 1180, 1, FRAME, subjects(3), after)
    fresh = MoveClock([])
    fresh._subject_scores(103, 1180, 1, (), after)
    assert out is None
    assert clock.next_probe == 0
    assert set(clock.proposals) == set(fresh.proposals) == {valid_child.timing.evidence.key, independent.timing.evidence.key}

    # Case 2: Caller passes a mutable list and mutates its middle element in place.
    mutable = [parent, spare, independent]
    clock_list = MoveClock([])
    installs = 0
    real_install = clock_list.phases.install

    def _counting_install(templates):
        nonlocal installs
        installs += 1
        return real_install(templates)

    clock_list.phases.install = _counting_install
    _feed_peak(clock_list, subjects, mutable)
    assert installs == 1 and pk in clock_list.peaks

    mutable[1] = valid_child
    out_list = clock_list.observe(103, 1180, 1, FRAME, subjects(3), mutable)
    assert installs == 2
    assert out_list is None and clock_list.next_probe == 0
    assert set(clock_list.proposals) == {valid_child.timing.evidence.key, independent.timing.evidence.key}

    # Unchanged subsequent frame with the same list does not reinstall.
    assert clock_list.observe(104, 1240, 1, FRAME, subjects(4), mutable) is None
    assert installs == 2


def test_empty_studies_without_peaks_or_stages_clears_cached_proposals_weak_and_templates():
    a, _b, c, _d = _descriptors()
    parent = _study(a, 1)
    independent = _study(c, 3)

    clock = MoveClock([])
    installs = 0
    real_install = clock.phases.install

    def _counting_install(templates):
        nonlocal installs
        installs += 1
        return real_install(templates)

    clock.phases.install = _counting_install
    assert clock.observe(5, 420, 1, FRAME, (), (parent, independent)) is None
    assert installs == 1
    assert len(clock.proposals) == 2 and len(clock.weak) == 2 and len(clock.phases.templates) == 2
    assert not clock.peaks and not clock.phases.proposals

    assert clock.observe(6, 470, 1, FRAME, (), ()) is None
    assert installs == 2
    assert clock.proposals == {}
    assert clock.weak == []
    assert clock.phases.templates == []
    assert clock.phases.matrix is None
    assert clock.study_count == 0

    # Subsequent empty frames remain a fast no-op without reinstalling.
    assert clock.observe(7, 520, 1, FRAME, (), ()) is None
    assert installs == 2
