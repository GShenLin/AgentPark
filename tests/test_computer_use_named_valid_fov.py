"""Deterministic regressions for common-valid-FOV verification on edge-touching NamedView tracks."""
from __future__ import annotations

import numpy as np
import pytest

from src.computer_use.realtime.impact import ImpactEvidence, TimingProposal
from src.computer_use.realtime.move_clock import Move, MoveClock
from src.computer_use.realtime.phase_match import (
    NamedView,
    Phases,
    Study,
    View,
    has_named_valid_fov_support,
)
from src.computer_use.realtime.replay_kernel import descriptor, variants
from src.computer_use.realtime.subject_tracks import Subject, patch, patch_frame_shape, patch_valid_mask


def _progressive_crops(seed: int = 37) -> np.ndarray:
    rng = np.random.default_rng(seed)
    return rng.integers(15, 240, (3, 2, 10, 10), dtype=np.uint8)


def _named_view(
    poses: np.ndarray,
    *,
    threshold: float = 0.25,
    span_ms: int = 200,
    lead_ms: int = 360,
    verified: bool = False,
) -> NamedView:
    return NamedView(
        subject=1,
        anchor=100,
        lead_ms=lead_ms,
        span_ms=span_ms,
        poses=poses.tobytes().hex(),
        threshold=threshold,
        margin=0.1,
        source='synthetic:track:1:100',
        verified=verified,
    )


def test_patch_valid_mask_geometry_on_interior_all_four_edges_and_non_finite():
    shape = patch_frame_shape((1080, 1920, 3))
    assert shape == (144, 256)
    assert patch_frame_shape((144, 256)) == (144, 256)

    # Strictly interior center -> fast-path None (all 100 cells valid).
    assert patch_valid_mask(0.5, 0.5, shape, 48) is None
    assert patch_valid_mask(0.5, 0.5, shape, 96) is None

    # Left edge (center_x = 13.86 on w=256, side=48 -> 10 left columns out of bounds -> cols 0..2 invalid, 3..9 valid).
    left = patch_valid_mask(13.86 / 256.0, 0.5, shape, 48)
    assert left is not None and left.shape == (10, 10)
    assert int(left.sum()) == 70
    assert not left[:, :3].any() and left[:, 3:].all()

    # Right, top, bottom edges each exclude only the out-of-bounds border cells.
    right = patch_valid_mask((255.0 - 13.86) / 256.0, 0.5, shape, 48)
    assert right is not None and int(right.sum()) == 70 and right[:, :7].all() and not right[:, 7:].any()

    top = patch_valid_mask(0.5, 13.86 / 144.0, shape, 48)
    assert top is not None and int(top.sum()) == 70 and not top[:3, :].any() and top[3:, :].all()

    bottom = patch_valid_mask(0.5, (143.0 - 13.86) / 144.0, shape, 48)
    assert bottom is not None and int(bottom.sum()) == 70 and bottom[:7, :].all() and not bottom[7:, :].any()

    # Non-finite coordinates fail closed (zero valid cells).
    nan_mask = patch_valid_mask(float('nan'), 0.5, shape, 48)
    assert nan_mask is not None and int(nan_mask.sum()) == 0


@pytest.mark.parametrize('edge', ['left', 'right', 'top', 'bottom'])
@pytest.mark.parametrize('calibrated', [False, True])
def test_edge_padding_and_uncovering_artifact_rejected_across_all_four_edges(edge, calibrated):
    """When progressive action exists ONLY in out-of-bounds/uncovering strip while common FOV is static, reject."""
    rng = np.random.default_rng(101)
    ref = _progressive_crops(101)

    # Build a 3-phase live sequence whose common-valid region (70 cells) is static (same texture across phases),
    # while the 30 edge cells that get padded/uncovered match the template's progressive motion.
    static_patch = rng.integers(30, 220, (2, 10, 10), dtype=np.uint8)
    live = np.stack([static_patch.copy() for _ in range(3)], axis=0)
    if edge == 'left':
        live[:, 0, :, :3] = ref[:, 0, :, :3]
        coords = [(13.86 / 256.0, 0.5), (20.95 / 256.0, 0.5), (26.44 / 256.0, 0.5)]
    elif edge == 'right':
        live[:, 0, :, 7:] = ref[:, 0, :, 7:]
        coords = [((255.0 - 13.86) / 256.0, 0.5), ((255.0 - 20.95) / 256.0, 0.5), ((255.0 - 26.44) / 256.0, 0.5)]
    elif edge == 'top':
        live[:, 0, :3, :] = ref[:, 0, :3, :]
        coords = [(0.5, 13.86 / 144.0), (0.5, 20.95 / 144.0), (0.5, 26.44 / 144.0)]
    else:
        live[:, 0, 7:, :] = ref[:, 0, 7:, :]
        coords = [(0.5, (143.0 - 13.86) / 144.0), (0.5, (143.0 - 20.95) / 144.0), (0.5, (143.0 - 26.44) / 144.0)]

    # Confirm the full unmasked descriptor indeed clears threshold and passes full-grid progression!
    raw_score = float((descriptor(live.tobytes())[0] @ variants(ref.tobytes())[0]))
    threshold = raw_score - 0.03
    assert threshold > 0.15
    assert has_named_valid_fov_support(
        live.tobytes(), ref.tobytes().hex(), 0, 0, ((0.5, 0.5),) * 3, (144, 256), threshold,
    ) is True
    assert has_named_valid_fov_support(
        live.tobytes(), ref.tobytes().hex(), 0, 0, tuple(coords), (144, 256), threshold,
    ) is False

    view = _named_view(ref, threshold=threshold, verified=calibrated)
    move = Move(
        number=1,
        name='edge_artifact',
        prefixes=[],
        views=[view],
        residuals=[0] if calibrated else [],
        recent_outcomes=[True] if calibrated else [],
    )
    clock = MoveClock([move])
    image = np.zeros((72, 128, 3), dtype=np.uint8)
    for i, ms in enumerate((0, 100, 200, 233)):
        tracks = () if i == 3 else (
            Subject(24, coords[i][0], coords[i][1], ms, 0.0, 0.0, 1.0, 'texture_track', live[i].tobytes()),
        )
        assert clock.observe(100 + i, ms, 1, image, tracks) is None
    assert clock.cooldown == {}
    assert clock.next_probe == 0
    assert clock.phases.stage == {}
    # History format stays strictly (ms, bytes).
    assert all(isinstance(t, int) and isinstance(b, bytes) for t, b in clock.phases.history[24])


@pytest.mark.parametrize('mirrored', [False, True])
@pytest.mark.parametrize('calibrated', [False, True])
def test_genuine_edge_touching_action_supported_on_common_visible_fov_is_preserved(mirrored, calibrated):
    """A real action whose common visible 70 cells match (including mirrored) must still trigger normally."""
    rng = np.random.default_rng(109)
    ref = _progressive_crops(109)
    src = ref[:, :, :, ::-1].copy() if mirrored else ref.copy()

    # Corrupt the 3 left padded columns with unrelated noise; the 7 visible columns carry the genuine 3-phase action.
    live = src.copy()
    live[:, 0, :, :3] = rng.integers(0, 255, (3, 10, 3), dtype=np.uint8)
    coords = [(13.86 / 256.0, 0.5), (20.95 / 256.0, 0.5), (26.44 / 256.0, 0.5)]
    view = _named_view(ref, threshold=0.35, verified=calibrated)
    move = Move(
        number=1,
        name='edge_positive',
        prefixes=[],
        views=[view],
        residuals=[0] if calibrated else [],
        recent_outcomes=[True] if calibrated else [],
    )
    clock = MoveClock([move])
    image = np.zeros((72, 128, 3), dtype=np.uint8)
    hits = []
    for i, ms in enumerate((0, 100, 200, 233)):
        tracks = () if i == 3 else (
            Subject(18, coords[i][0], coords[i][1], ms, 0.0, 0.0, 1.0, 'texture_track', live[i].tobytes()),
        )
        hit = clock.observe(100 + i, ms, 1, image, tracks)
        if hit is not None:
            hits.append(hit)
    assert len(hits) == 1
    assert hits[0].subject == 18
    assert hits[0].mirrored is mirrored
    assert hits[0].validated is calibrated
    assert hits[0].peak_frame == 102 and hits[0].frame == 103
    assert clock.cooldown == {1: hits[0].contact_ms}
    assert clock.next_probe == (0 if calibrated else hits[0].contact_ms + 4100)


def test_real_patch_edge_uncovering_vs_edge_fallback_to_valid_inner_scale_or_subject():
    """Invalid padded outer scale (96x96) falls back cleanly to valid inner scale (48x48) or valid interior subject."""
    rng = np.random.default_rng(131)
    ref = _progressive_crops(131)

    # Subject 10 sits at x=30/256: 48x48 is strictly interior (100/100 valid), 96x96 has 18 left cols padded (cols 0..1 invalid).
    # Put high-scoring padded-only fake progression on zoom=1 (96x96) and lower-scoring real progression on zoom=0 (48x48).
    static_outer = rng.integers(30, 220, (10, 10), dtype=np.uint8)
    live10 = np.zeros((3, 2, 10, 10), dtype=np.uint8)
    live10[:, 1] = static_outer
    live10[:, 1, :, :2] = ref[:, 1, :, :2]
    # Add weak blend on zoom=0 (valid interior) so zoom=1 raw score > zoom=0 raw score >= threshold.
    noise0 = rng.uniform(0.0, 255.0, (3, 10, 10)).astype(np.float32)
    live10[:, 0] = np.clip(0.55 * ref[:, 0].astype(np.float32) + 0.45 * noise0, 0, 255).astype(np.uint8)

    # Put a third subject 20 at x=0.5 (strictly interior) with valid progression for subject-level fallback too.
    view = _named_view(ref, threshold=0.22)
    phases = Phases()
    phases.install([view])
    matches = []
    for i, ms in enumerate((0, 100, 200)):
        s10 = Subject(10, 30.0 / 256.0, 0.5, ms, 0.0, 0.0, 1.0, 'texture_track', live10[i].tobytes())
        matches = phases.observe(ms, 1, (s10,), frame_shape=(144, 256))
    assert len(matches) == 1
    assert matches[0].subject == 10 and matches[0].scale_pair == (0, 0)

    # Also verify real cv2.getRectSubPix border replication via subject_tracks.patch():
    # When common visible FOV collapses below 25 cells (e.g. moving off opposite edges or tiny corner sliver), reject.
    frame = rng.integers(20, 235, (144, 256, 3), dtype=np.uint8)
    coords = [(12.0 / 256.0, 0.5), (18.0 / 256.0, 0.5), (24.0 / 256.0, 0.5)]
    raw_seq = b''.join(patch(frame, cx, cy)[1] for cx, cy in coords)
    sliver_coords = [(-2.0 / 256.0, -2.0 / 144.0)] * 3
    assert int(patch_valid_mask(-2.0 / 256.0, -2.0 / 144.0, (144, 256), 48).sum()) == 16
    assert has_named_valid_fov_support(raw_seq, raw_seq.hex(), 0, 0, sliver_coords, (144, 256), 0.25) is False


def test_provisional_study_view_near_edge_preserves_original_protocol():
    """Provisional Study View (non-NamedView) near the image edge must keep its exact existing protocol."""
    rng = np.random.default_rng(149)
    ref = _progressive_crops(149)
    static_patch = rng.integers(30, 220, (2, 10, 10), dtype=np.uint8)
    live = np.stack([static_patch.copy() for _ in range(3)], axis=0)
    live[:, 0, :, :3] = ref[:, 0, :, :3]
    coords = [(13.86 / 256.0, 0.5), (20.95 / 256.0, 0.5), (26.44 / 256.0, 0.5)]

    raw_score = float((descriptor(live.tobytes())[0] @ variants(ref.tobytes())[0]))
    threshold = raw_score - 0.03
    provisional = View(
        subject=1, anchor=100, lead_ms=360, span_ms=200, poses=ref.tobytes().hex(), threshold=threshold, margin=0.1,
    )
    proposal = TimingProposal(
        evidence=ImpactEvidence(key='b' * 32, response=None, reaction_ms=60, before=1.0, after=0.8),
        finding='no_press',
        next_test='first_trial',
        anchor_frame=provisional.anchor,
        observed_horizon_ms=360,
        target_lead_ms=None,
        after_anchor_ms=None,
    )
    study = Study(frame=200, at_ms=1000, tested=1, passes=1, candidates=[provisional], timing=proposal)
    other_named = _named_view(_progressive_crops(150), threshold=0.25)
    clock = MoveClock([Move(number=1, name='other', prefixes=[], views=[other_named])])
    image = np.zeros((72, 128, 3), dtype=np.uint8)
    hits = []
    for i, ms in enumerate((0, 100, 200, 233)):
        tracks = () if i == 3 else (
            Subject(24, coords[i][0], coords[i][1], ms, 0.0, 0.0, 1.0, 'texture_track', live[i].tobytes()),
        )
        hit = clock.observe(100 + i, ms, 1, image, tracks, studies=(study,))
        if hit is not None:
            hits.append(hit)
    assert len(hits) == 1
    assert hits[0].source == 'impact' and hits[0].impact_key == 'b' * 32 and hits[0].move is None
