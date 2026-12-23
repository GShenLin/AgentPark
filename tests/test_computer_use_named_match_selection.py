"""Deterministic regressions for NamedView candidate tie-order, exact threshold, and non-finite handling."""
from __future__ import annotations

from dataclasses import asdict

import numpy as np
import pytest

from src.computer_use.realtime.move_clock import Move, MoveClock
from src.computer_use.realtime.phase_match import NamedView, Phases, View, has_named_phase_progression
from src.computer_use.realtime.replay_kernel import descriptor, triplet, variants
from src.computer_use.realtime.subject_tracks import Subject


def _shared_base_pair(seed: int = 51) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Return (ref, valid_live, frozen_invalid) where frozen scores strictly higher than valid_live."""
    rng = np.random.default_rng(seed)
    base = rng.uniform(40.0, 210.0, (2, 10, 10)).astype(np.float32)
    ref = np.stack([
        np.clip(base + rng.normal(0.0, 25.0, base.shape), 0, 255) for _ in range(3)
    ], axis=0).astype(np.uint8)
    frozen = np.stack([ref[2]] * 3, axis=0)
    noise = np.random.default_rng(seed).uniform(0.0, 255.0, ref.shape).astype(np.float32)
    live = np.clip(0.32 * ref.astype(np.float32) + 0.68 * noise, 0, 255).astype(np.uint8)
    return ref, live, frozen


def _named_view(ref: np.ndarray, *, threshold: float, verified: bool = False, span_ms: int = 200) -> NamedView:
    return NamedView(
        subject=1,
        anchor=100,
        lead_ms=360,
        span_ms=span_ms,
        poses=ref.tobytes().hex(),
        threshold=threshold,
        margin=0.1,
        source='synthetic:track:1:100',
        verified=verified,
    )


def _run_clock(
    view: NamedView,
    *,
    calibrated: bool,
    subjects: tuple[int, ...],
    times: list[int],
    which: list[int | None],
    live: np.ndarray,
    frozen: np.ndarray,
) -> dict:
    move = Move(
        number=1,
        name='synthetic',
        prefixes=[],
        views=[view.model_copy(update={'verified': calibrated})],
        residuals=[0] if calibrated else [],
        recent_outcomes=[True] if calibrated else [],
    )
    clock = MoveClock([move])
    image = np.zeros((72, 128, 3), np.uint8)
    hits = []
    for i, (ms, idx) in enumerate(zip(times, which)):
        tracks = [
            Subject(sid, 0.5, 0.5, ms, 0.0, 0.0, 1.0, 'texture_track', (frozen if sid == 10 else live)[idx].tobytes())
            for sid in subjects
        ] if idx is not None else []
        hit = clock.observe(100 + i, ms, 1, image, tracks)
        if hit is not None:
            hits.append(asdict(hit))
    return dict(
        hits=hits,
        cooldown=dict(clock.cooldown),
        stage=dict(clock.phases.stage),
        next_probe=clock.next_probe,
        history=clock.phases.history,
        spans=list(clock.phases.spans),
    )


@pytest.mark.parametrize('threshold', [0.22, 0.27])
@pytest.mark.parametrize('calibrated', [False, True])
def test_stationary_competitor_order_preserves_equal_score_span_tie_and_contact(threshold, calibrated):
    ref, live, frozen = _shared_base_pair(51)
    frozen = frozen.copy()
    frozen[:, 1] = np.random.default_rng(1234).integers(80, 175, (10, 10), dtype=np.uint8)
    view = _named_view(ref, threshold=threshold, verified=calibrated)
    times = [0, 88, 108, 180, 240, 273]
    which: list[int | None] = [0, 0, 1, 1, 2, None]

    control = _run_clock(
        view, calibrated=calibrated, subjects=(20,), times=times, which=which, live=live, frozen=frozen,
    )
    assert len(control['hits']) == 1
    assert control['hits'][0]['subject'] == 20
    assert control['hits'][0]['tempo'] == pytest.approx(1.0)
    assert control['hits'][0]['contact_ms'] == 600
    assert control['hits'][0]['validated'] is calibrated

    # Confirm spans 200 and 280 select the exact same frames and exact same raw score.
    hist20 = control['history'][20]
    raw200 = triplet(hist20, 200)
    raw280 = triplet(hist20, 280)
    assert raw200 is not None and raw200 == raw280

    for order in [(20, 10), (10, 20)]:
        actual = _run_clock(
            view, calibrated=calibrated, subjects=order, times=times, which=which, live=live, frozen=frozen,
        )
        assert actual['hits'] == control['hits']
        assert actual['cooldown'] == control['cooldown']
        assert actual['stage'] == control['stage']
        assert actual['next_probe'] == control['next_probe']

    only_invalid = _run_clock(
        view, calibrated=calibrated, subjects=(10,), times=times, which=which, live=live, frozen=frozen,
    )
    assert only_invalid['hits'] == []
    assert only_invalid['cooldown'] == {}
    assert only_invalid['stage'] == {}
    assert only_invalid['next_probe'] == 0


@pytest.mark.parametrize('invalid_pos', [0, 2, 5])
def test_best_named_match_matches_valid_only_argmax_on_multiway_ties(invalid_pos):
    ref, live, frozen = _shared_base_pair(51)
    view = _named_view(ref, threshold=0.22)
    phases = Phases()
    phases.install([view])

    live_desc = descriptor(live.tobytes())
    frozen_desc = descriptor(frozen.tobytes())
    assert has_named_phase_progression(live_desc[0], phases.matrix[0])
    assert not has_named_phase_progression(frozen_desc[0], phases.matrix[0])

    # Build 5 tied valid queries (different spans/subjects) and insert 1 higher-scoring invalid query at any slot.
    valid_entries = [
        (20, 200, live_desc),
        (20, 240, live_desc),
        (20, 280, live_desc),
        (30, 200, live_desc),
        (30, 280, live_desc),
    ]
    queries = list(valid_entries)
    queries.insert(invalid_pos, (10, 200, frozen_desc))

    slab = np.full((len(queries), 2, 4), -1.0, dtype=np.float32)
    for q_idx, (sid, _, _) in enumerate(queries):
        slab[q_idx, 0, 0] = np.float32(0.35 if sid == 10 else 0.27)
    # Also add an equal-score tie across ref variants on the first valid query (ref=0 vs ref=1).
    first_valid_q = next(idx for idx, (sid, _, _) in enumerate(queries) if sid != 10)
    slab[first_valid_q, 0, 1] = np.float32(0.27)

    hit = phases._best_named_match(0, view, slab, queries, ms=240)
    assert hit is not None
    # Removing the invalid entry leaves first_valid_q (subject=20, span=200, zoom=0, ref=0) as argmax.
    assert hit.subject == 20
    assert hit.tempo == pytest.approx(1.0)
    assert hit.contact == 600
    assert hit.scale_pair == (0, 0)
    assert hit.mirror is False


@pytest.mark.parametrize('frac', [-0.25, 0.0, 0.25, 1.0])
@pytest.mark.parametrize('calibrated', [False, True])
def test_fallback_threshold_enforces_exact_unrounded_float64_boundary(frac, calibrated):
    ref, live, frozen = _shared_base_pair(51)
    raw_val = float((descriptor(live.tobytes()) @ variants(ref.tobytes()).T).max())
    step32 = float(np.spacing(np.float32(raw_val)))
    threshold = raw_val + frac * step32
    if frac == 0.25:
        # Prove this case specifically hits float32 downcasting: float32(threshold) rounds down to float32(raw_val).
        assert raw_val < threshold
        assert np.float32(threshold) == np.float32(raw_val)

    view = _named_view(ref, threshold=threshold, verified=calibrated)
    times = [0, 100, 200, 233]
    which: list[int | None] = [0, 1, 2, None]
    expect = raw_val >= threshold

    for order in [(20,), (10, 20), (20, 10), (10,)]:
        res = _run_clock(
            view, calibrated=calibrated, subjects=order, times=times, which=which, live=live, frozen=frozen,
        )
        should_hit = expect and (20 in order)
        assert len(res['hits']) == int(should_hit)
        if should_hit:
            hit = res['hits'][0]
            assert hit['subject'] == 20
            assert hit['validated'] is calibrated
            assert hit['peak_frame'] == 102 and hit['frame'] == 103
            assert hit['contact_ms'] == 560
            assert res['cooldown'] == {1: 560}
            assert res['next_probe'] == (0 if calibrated else 4660)
            assert list(res['stage']) == [20]
        else:
            assert res['cooldown'] == {}
            assert res['next_probe'] == 0
            assert res['stage'] == {}


@pytest.mark.parametrize('bad_val', [np.nan, np.inf, -np.inf])
def test_best_named_match_excludes_non_finite_scores_and_keeps_valid_finite_fallback(bad_val):
    ref, live, frozen = _shared_base_pair(51)
    live_desc = descriptor(live.tobytes())
    frozen_desc = descriptor(frozen.tobytes())
    raw_val = float((live_desc @ variants(ref.tobytes()).T).max())
    step32 = float(np.spacing(np.float32(raw_val)))

    # 1) Valid finite entry at exact equality passes even when another slot is NaN/+inf/-inf.
    view_eq = _named_view(ref, threshold=raw_val)
    phases = Phases()
    phases.install([view_eq])
    queries = [(10, 200, frozen_desc), (20, 200, live_desc)]
    slab = np.full((2, 2, 4), -1.0, dtype=np.float32)
    slab[0, 0, 0] = np.float32(bad_val)
    slab[1, 0, 0] = np.float32(raw_val)
    hit = phases._best_named_match(0, view_eq, slab, queries, ms=200)
    assert hit is not None and hit.subject == 20 and hit.contact == 560

    # 2) Strictly below threshold (by 0.25 ulp32) is still rejected when another slot is NaN/+inf/-inf.
    view_hi = _named_view(ref, threshold=raw_val + 0.25 * step32)
    phases.install([view_hi])
    assert phases._best_named_match(0, view_hi, slab, queries, ms=200) is None

    # 3) All non-finite slab returns None cleanly.
    only_bad = np.full((2, 2, 4), np.float32(bad_val), dtype=np.float32)
    assert phases._best_named_match(0, view_eq, only_bad, queries, ms=200) is None


def test_provisional_view_contract_unchanged_beside_named_view_exact_threshold():
    ref, live, frozen = _shared_base_pair(51)
    raw_val = float((descriptor(live.tobytes()) @ variants(ref.tobytes()).T).max())
    step32 = float(np.spacing(np.float32(raw_val)))
    threshold = raw_val + 0.25 * step32

    named = _named_view(ref, threshold=threshold)
    provisional = View(
        subject=1, anchor=100, lead_ms=360, span_ms=200, poses=ref.tobytes().hex(), threshold=threshold, margin=0.1,
    )
    phases = Phases()
    phases.install([named, provisional])
    matches = []
    for i, ms in enumerate([0, 100, 200]):
        subjects = [
            Subject(10, 0.5, 0.5, ms, 0.0, 0.0, 1.0, 'texture_track', frozen[i].tobytes()),
            Subject(20, 0.5, 0.5, ms, 0.0, 0.0, 1.0, 'texture_track', live[i].tobytes()),
        ]
        matches = phases.observe(ms, 1, subjects)
    # NamedView rejects both (10 is stationary, 20 is strictly below float64 threshold);
    # provisional View keeps its original protocol and matches the higher-scoring subject 10.
    assert [m.item for m in matches] == [1]
    assert matches[0].subject == 10
