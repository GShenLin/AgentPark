"""Deterministic regressions for NamedView temporal phase progression in Phases.observe."""
from __future__ import annotations

import numpy as np
import pytest

from src.computer_use.realtime.impact import ImpactEvidence, TimingProposal
from src.computer_use.realtime.move_clock import Move, MoveClock
from src.computer_use.realtime.phase_match import NamedView, Phases, Study, View, has_named_phase_progression
from src.computer_use.realtime.replay_kernel import descriptor, variants
from src.computer_use.realtime.subject_tracks import Subject


def _distinct_triplet(seed: int = 17) -> np.ndarray:
    """Three distinct 2-scale 10x10 crops representing a genuine 3-phase movement."""
    rng = np.random.default_rng(seed)
    return rng.integers(15, 240, (3, 2, 10, 10), dtype=np.uint8)


def _shared_base_triplet(seed: int = 31, delta_std: float = 25.0) -> np.ndarray:
    """Three progressive crops sharing enough static appearance that a frozen crop clears threshold ~0.25."""
    rng = np.random.default_rng(seed)
    base = rng.uniform(40.0, 210.0, (2, 10, 10)).astype(np.float32)
    return np.stack([
        np.clip(base + rng.normal(0.0, delta_std, base.shape), 0, 255) for _ in range(3)
    ], axis=0).astype(np.uint8)


def _symmetric_return_triplet(seed: int = 23) -> np.ndarray:
    """Back-and-forth swing A -> B -> A' where endpoints resemble each other and midpoint is distinct."""
    rng = np.random.default_rng(seed)
    start = rng.integers(25, 225, (2, 10, 10), dtype=np.uint8)
    apex = rng.integers(25, 225, (2, 10, 10), dtype=np.uint8)
    end = np.clip(start.astype(np.int16) + rng.integers(-12, 13, start.shape), 0, 255).astype(np.uint8)
    return np.stack([start, apex, end], axis=0)


def _view_from_triplet(
    crops: np.ndarray,
    *,
    named: bool = True,
    threshold: float = 0.25,
    span_ms: int = 200,
    lead_ms: int = 360,
    verified: bool = False,
    source: str = 'synthetic:track:1:100',
) -> View:
    common = dict(
        subject=1,
        anchor=100,
        lead_ms=lead_ms,
        span_ms=span_ms,
        poses=crops.tobytes().hex(),
        threshold=threshold,
        margin=0.1,
    )
    if named:
        return NamedView(source=source, verified=verified, **common)
    return View(**common)


def _feed_phases(phases: Phases, crops_by_subject: dict[int, list[bytes]], *, times: list[int], phase_tag: str = 'texture_track'):
    matches = []
    for i, ms in enumerate(times):
        subjects = [
            Subject(sid, 0.45, 0.45, ms, 0.0, 0.0, 1.0, phase_tag, seq[i])
            for sid, seq in crops_by_subject.items()
            if i < len(seq)
        ]
        matches = phases.observe(ms, 1, subjects)
    return matches


def _run_named_clock(view: NamedView, seq: list[bytes], *, validated: bool, phase_tag: str = 'texture_track'):
    move = Move(
        number=1,
        name='arc',
        prefixes=[],
        views=[view.model_copy(update={'verified': validated})],
        residuals=[-80] if validated else [],
        recent_outcomes=[True] if validated else [],
    )
    clock = MoveClock([move])
    image = np.zeros((72, 128, 3), np.uint8)
    times = [0, view.span_ms // 4, view.span_ms // 2, 3 * view.span_ms // 4, view.span_ms, view.span_ms + 33]
    hits = []
    for i, ms in enumerate(times):
        tracks = () if i == 5 else (Subject(44, 0.45, 0.45, ms, 0.0, 0.0, 1.0, phase_tag, seq[i // 2]),)
        hit = clock.observe(100 + i * 3, ms, 1, image, tracks)
        if hit is not None:
            hits.append(hit)
    return clock, hits


@pytest.mark.parametrize('frozen_idx', [0, 1, 2])
@pytest.mark.parametrize('validated', [False, True])
def test_frozen_static_crops_never_trigger_named_view_even_above_threshold(frozen_idx, validated):
    crops = _shared_base_triplet(31, delta_std=28.0)
    view = _view_from_triplet(crops, threshold=0.25)

    # Confirm the raw frozen dot-product indeed clears view.threshold without the progression gate.
    frozen = np.stack([crops[frozen_idx]] * 3, axis=0)
    raw_score = float((descriptor(frozen.tobytes()) @ variants(crops.tobytes()).T).max())
    assert raw_score >= view.threshold

    clock, hits = _run_named_clock(view, [crops[frozen_idx].tobytes()] * 3, validated=validated)
    assert hits == []
    assert clock.cooldown == {}
    assert clock.next_probe == 0
    assert clock.phases.stage == {}


@pytest.mark.parametrize('mode', ['all_last_pose', 'first_first_last', 'frozen_with_jitter'])
def test_locked_or_collapsed_phase_sequences_rejected_while_progressive_passes(mode):
    rng = np.random.default_rng(41)
    crops = _shared_base_triplet(41, delta_std=26.0) if mode == 'frozen_with_jitter' else _distinct_triplet(41)
    view = _view_from_triplet(crops, threshold=0.22)
    f = crops.astype(np.float32)

    if mode == 'all_last_pose':
        # All three frames lean toward template pose 2 (like rigid staircase drift).
        seq_arr = np.stack([
            0.70 * f[2] + 0.15 * f[0] + 0.15 * rng.uniform(0, 255, f[0].shape),
            0.78 * f[2] + 0.12 * f[1] + 0.10 * rng.uniform(0, 255, f[0].shape),
            0.95 * f[2] + 0.05 * rng.uniform(0, 255, f[0].shape),
        ], axis=0)
    elif mode == 'first_first_last':
        # First two frames both prefer pose 0 (collapsed adjacent phase, missing distinct middle pose).
        seq_arr = np.stack([
            0.90 * f[0] + 0.10 * rng.uniform(0, 255, f[0].shape),
            0.72 * f[0] + 0.28 * f[1],
            0.90 * f[2] + 0.10 * rng.uniform(0, 255, f[0].shape),
        ], axis=0)
    else:
        # Frozen crop with small sensor/JPEG jitter.
        seq_arr = np.stack([f[2] + rng.normal(0, 2.0, f[2].shape) for _ in range(3)], axis=0)
    seq_u8 = np.clip(seq_arr, 0, 255).astype(np.uint8)

    # Confirm the raw score clears threshold before progression filtering.
    raw_score = float((descriptor(seq_u8.tobytes()) @ variants(crops.tobytes()).T).max())
    assert raw_score >= view.threshold

    clock, hits = _run_named_clock(view, [seq_u8[i].tobytes() for i in range(3)], validated=False)
    assert hits == [], mode

    # Contrast: noisy but genuinely progressive 0->1->2 sequence on the same view passes.
    noise = 12.0 if mode == 'frozen_with_jitter' else 35.0
    prog = np.clip(np.stack([f[i] + rng.normal(0, noise, f[i].shape) for i in range(3)], axis=0), 0, 255).astype(np.uint8)
    clock_ok, hits_ok = _run_named_clock(view, [prog[i].tobytes() for i in range(3)], validated=False)
    assert len(hits_ok) == 1
    assert hits_ok[0].peak_frame == 112 and hits_ok[0].frame == 115
    assert clock_ok.cooldown[1] == hits_ok[0].contact_ms


def _weak_valid_blend(crops: np.ndarray, rng: np.random.Generator, weight: float) -> np.ndarray:
    """Blend a progressive triplet with independent texture so score sits cleanly below frozen score."""
    noise = rng.uniform(0.0, 255.0, crops.shape).astype(np.float32)
    return np.clip(weight * crops.astype(np.float32) + (1.0 - weight) * noise, 0, 255).astype(np.uint8)


def test_higher_scoring_invalid_subject_does_not_mask_valid_subject():
    rng = np.random.default_rng(51)
    crops = _shared_base_triplet(51, delta_std=25.0)
    view = _view_from_triplet(crops, threshold=0.22)

    # Subject 10: frozen pose 2 -> high static score (~0.33), invalid.
    frozen = np.stack([crops[2]] * 3, axis=0)
    # Subject 20: genuinely progressive but noisier -> lower score (~0.27 >= 0.22), valid.
    valid = _weak_valid_blend(crops, rng, weight=0.32)
    s_invalid = float((descriptor(frozen.tobytes()) @ variants(crops.tobytes()).T).max())
    s_valid = float((descriptor(valid.tobytes()) @ variants(crops.tobytes()).T).max())
    assert s_invalid > s_valid >= view.threshold

    phases = Phases()
    phases.install([view])
    matches = _feed_phases(
        phases,
        {10: [frozen[i].tobytes() for i in range(3)], 20: [valid[i].tobytes() for i in range(3)]},
        times=[0, 100, 200],
    )
    assert len(matches) == 1
    assert matches[0].subject == 20


def test_higher_scoring_invalid_scale_and_mirror_do_not_mask_valid_alternative():
    rng = np.random.default_rng(61)
    # Scale 0 of template is close to a shared base (high frozen score); scale 1 has distinct mirrored action.
    base = rng.uniform(40.0, 210.0, (10, 10)).astype(np.float32)
    s0 = np.stack([np.clip(base + rng.normal(0, 20, (10, 10)), 0, 255) for _ in range(3)], axis=0).astype(np.uint8)
    s1 = rng.integers(15, 240, (3, 10, 10), dtype=np.uint8)
    crops = np.stack([s0, s1], axis=1)  # shape (3, 2, 10, 10)
    view = _view_from_triplet(crops, threshold=0.22)

    # Live subject: scale 0 is frozen (higher raw score on unmirrored scale 0),
    # scale 1 is a noisier MIRRORED copy of template scale 1 (lower raw score >= threshold, valid).
    live_s0 = np.stack([s0[2]] * 3, axis=0)
    live_s1 = _weak_valid_blend(s1[:, :, ::-1], rng, weight=0.28)
    live = np.stack([live_s0, live_s1], axis=1)

    sc = descriptor(live.tobytes()) @ variants(crops.tobytes()).T
    assert float(sc[0, 0]) > float(sc[1, 3]) >= view.threshold

    phases = Phases()
    phases.install([view])
    matches = _feed_phases(phases, {7: [live[i].tobytes() for i in range(3)]}, times=[0, 100, 200])
    assert len(matches) == 1
    assert matches[0].subject == 7 and matches[0].mirror is True and matches[0].scale_pair == (1, 1)


def test_higher_scoring_invalid_span_does_not_mask_valid_span():
    rng = np.random.default_rng(71)
    crops = _distinct_triplet(71)
    view = _view_from_triplet(crops, threshold=0.25, span_ms=160)

    # Timeline at ms = [0, 80, 100, 140, 200]:
    # - span=200 samples (0, 100, 200) -> [crops[0], 0.65*crops[0]+0.35*crops[1], p2] (collapsed [0,0,2], higher score).
    # - span=120 samples (80, 140, 200) -> [p0, p1, p2] (progressive [0,1,2], lower score >= threshold, tempo=0.75).
    blended = _weak_valid_blend(crops, rng, weight=0.22)
    p0, p1 = blended[0], blended[1]
    p2 = _weak_valid_blend(crops[2], rng, weight=0.50)
    mid_collapsed = np.clip(0.65 * crops[0].astype(np.float32) + 0.35 * crops[1].astype(np.float32), 0, 255).astype(np.uint8)
    invalid_sc = float((descriptor(np.stack([crops[0], mid_collapsed, p2]).tobytes()) @ variants(crops.tobytes()).T).max())
    valid_sc = float((descriptor(np.stack([p0, p1, p2]).tobytes()) @ variants(crops.tobytes()).T).max())
    assert invalid_sc > valid_sc >= view.threshold

    phases = Phases()
    phases.install([view])
    times = [0, 80, 100, 140, 200]
    seq = [crops[0].tobytes(), p0.tobytes(), mid_collapsed.tobytes(), p1.tobytes(), p2.tobytes()]
    matches = _feed_phases(phases, {9: seq}, times=times)
    assert len(matches) == 1
    assert matches[0].subject == 9 and matches[0].tempo == pytest.approx(120 / 160)


def test_preserves_symmetric_return_swing_short_span_tempo_and_rejects_opposite_reversal():
    # Symmetric return-swing A -> B -> A': both forward (012) and reversed (210) are legitimate!
    sym = _symmetric_return_triplet(29)
    sym_view = _view_from_triplet(sym, threshold=0.35, span_ms=120, lead_ms=260)
    _, fwd_hits = _run_named_clock(sym_view, [sym[i].tobytes() for i in (0, 1, 2)], validated=True)
    _, rev_hits = _run_named_clock(sym_view, [sym[i].tobytes() for i in (2, 1, 0)], validated=False)
    assert len(fwd_hits) == 1 and fwd_hits[0].validated is True
    assert len(rev_hits) == 1 and rev_hits[0].validated is False

    # Opposite-endpoint reversal: p0 and p2 are exact negations (corr(p0, p2) == -1 < 0).
    rng = np.random.default_rng(83)
    p0 = rng.integers(30, 225, (2, 10, 10), dtype=np.uint8)
    p1 = rng.integers(30, 225, (2, 10, 10), dtype=np.uint8)
    p2 = (255 - p0).astype(np.uint8)
    opp = np.stack([p0, p1, p2], axis=0)
    opp_view = _view_from_triplet(opp, threshold=0.20, span_ms=120)
    assert len(_run_named_clock(opp_view, [opp[i].tobytes() for i in (0, 1, 2)], validated=False)[1]) == 1
    assert _run_named_clock(opp_view, [opp[i].tobytes() for i in (2, 1, 0)], validated=False)[1] == []


def test_provisional_impact_view_in_shared_phases_keeps_original_protocol_and_recall():
    crops = _shared_base_triplet(91, delta_std=25.0)
    named_view = _view_from_triplet(crops, named=True, threshold=0.25)
    provisional_view = _view_from_triplet(crops, named=False, threshold=0.25)

    # Shared Phases with both templates: frozen crop is blocked for NamedView (item 0),
    # while provisional View (item 1) preserves its exact recall and Match contract.
    phases = Phases()
    phases.install([named_view, provisional_view])
    frozen = [crops[2].tobytes()] * 3
    matches = _feed_phases(phases, {11: frozen}, times=[0, 100, 200])
    assert [m.item for m in matches] == [1]
    assert matches[0].subject == 11 and matches[0].contact == 560

    # End-to-end MoveClock: Study with provisional View still emits source='impact' and stages proposal.
    other_named = _view_from_triplet(_distinct_triplet(92), named=True, threshold=0.25)
    proposal = TimingProposal(
        evidence=ImpactEvidence(key='a' * 32, response=None, reaction_ms=60, before=1.0, after=0.8),
        finding='no_press',
        next_test='first_trial',
        anchor_frame=provisional_view.anchor,
        observed_horizon_ms=360,
        target_lead_ms=None,
        after_anchor_ms=None,
    )
    study = Study(frame=200, at_ms=1000, tested=1, passes=1, candidates=[provisional_view], timing=proposal)
    clock = MoveClock([Move(number=1, name='arc', prefixes=[], views=[other_named])])
    image = np.zeros((72, 128, 3), np.uint8)
    hits = []
    for i, ms in enumerate([0, 50, 100, 150, 200, 233]):
        tracks = () if i == 5 else (Subject(11, 0.45, 0.45, ms, 0.0, 0.0, 1.0, 'texture_track', crops[2].tobytes()),)
        hit = clock.observe(100 + i * 3, ms, 1, image, tracks, studies=(study,))
        if hit is not None:
            hits.append(hit)
    assert len(hits) == 1
    assert hits[0].source == 'impact' and hits[0].impact_key == 'a' * 32 and hits[0].move is None


def test_has_named_phase_progression_rejects_flat_and_non_finite_descriptors():
    crops = _distinct_triplet(97)
    ref = variants(crops.tobytes())[0]
    assert has_named_phase_progression(descriptor(crops.tobytes())[0], ref) is True
    assert has_named_phase_progression(np.zeros(500, dtype=np.float32), ref) is False

    nan_live = descriptor(crops.tobytes())[0].copy()
    nan_live[0] = np.nan
    assert has_named_phase_progression(nan_live, ref) is False

    inf_live = descriptor(crops.tobytes())[0].copy()
    inf_live[300] = np.inf
    assert has_named_phase_progression(inf_live, ref) is False
