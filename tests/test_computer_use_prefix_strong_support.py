"""Deterministic regressions for uncalibrated strong prefix non-global support."""
from __future__ import annotations

from types import SimpleNamespace as NS

import cv2
import numpy as np
import pytest

from src.computer_use.realtime import prefix_match as pm
from src.computer_use.realtime.move_clock import Move, MoveClock, Prefix, has_local_prefix_support
from src.computer_use.realtime.prefix_match import (
    feature,
    local_motion_evidence,
    locate,
    motion_support,
    sequence,
)


def _prefix_from_view(
    view: np.ndarray, *, x: int = 10, y: int = 4, w: int = 24, h: int = 18,
    noise_std: float = 8.0, threshold: float = 0.15, verified: bool = False,
) -> Prefix:
    rng = np.random.default_rng(29)
    patch = view[y:y + h, x:x + w].astype(np.float32)
    tmpl = patch.copy()
    for c in (0, 1, 2):
        tmpl[:, :, c] = patch[:, :, c] + rng.normal(0.0, noise_std, patch.shape[:2])
    tmpl = np.clip(tmpl, 0, 255).astype(np.uint8)
    tmpl[:, :, 3] = np.clip(
        128.0 + 1.5 * (tmpl[:, :, 2].astype(np.float32) - tmpl[:, :, 0].astype(np.float32)), 0, 255,
    ).astype(np.uint8)
    return Prefix(
        source='synthetic:strong_test', width=w, height=h, lead_ms=420,
        threshold=threshold, verified=verified, features=tmpl.tobytes().hex(),
    )


def _rigid_pan_frames(seed: int = 99) -> list[np.ndarray]:
    rng = np.random.default_rng(seed)
    canvas = cv2.GaussianBlur(rng.integers(0, 255, (160, 260, 3), dtype=np.uint8), (11, 11), 3)
    return [canvas[2 * i:2 * i + 112, 4 * i:4 * i + 192].copy() for i in range(6)]


def _run_clock(clock: MoveClock, frames: list[np.ndarray], *, subjects=()) -> list:
    return [
        hit
        for i, bgr in enumerate(frames)
        if (hit := clock.observe(100 + i, 1000 + i * 60, 1, bgr, subjects, ())) is not None
    ]


@pytest.mark.parametrize(
    'support, threshold, aligned, local_residual, validated, local_support, expected',
    [
        # Calibrated strong independent support passes without subjects or residual.
        (0.22, 0.19, None, None, True, None, True),
        (0.22, 0.19, None, 0.10, True, 0.02, True),
        # Uncalibrated strong support passes without subjects when non-global support >= 0.15
        # (even if pixel energy residual < 0.65 due to simultaneous background pan).
        (0.22, 0.19, None, 0.48, False, 0.18, True),
        (0.22, 0.19, None, 0.10, False, 0.15, True),
        # Uncalibrated strong support explained by global pan is rejected without local evidence.
        (0.22, 0.19, None, 0.14, False, 0.05, False),
        (0.22, 0.19, 8, 0.53, False, 0.10, False),
        (0.22, 0.19, None, 0.80, False, None, False),
        (0.22, 0.19, None, 0.80, False, float('nan'), False),
        (0.22, 0.19, None, 0.80, False, float('inf'), False),
        # Monotonicity: aligned subject + high local residual still satisfies the weak-branch floor.
        (0.20, 0.19, 8, 0.80, False, 0.11, True),
        # Weak branch unchanged for both calibrated and uncalibrated.
        (0.11, 0.19, 8, 0.70, False, 0.05, True),
        (0.11, 0.19, 8, 0.50, True, 0.20, False),
    ],
)
def test_has_local_prefix_support_calibrated_vs_uncalibrated_strong_boundaries(
    support, threshold, aligned, local_residual, validated, local_support, expected,
):
    assert has_local_prefix_support(support, threshold, aligned, local_residual, validated, local_support) is expected


def test_uncalibrated_strong_rigid_pan_rejected_while_calibrated_strong_preserved():
    frames = _rigid_pan_frames()
    view = sequence([(i * 60, feature(im)) for i, im in enumerate(frames[:5])], 1.0)
    assert view is not None
    prefix = _prefix_from_view(view, noise_std=6.0, threshold=0.18, verified=False)
    found = locate(view, prefix.array(), prefix.threshold)
    assert found is not None and motion_support(found[3], prefix.array()) >= max(0.15, prefix.threshold)

    res, lsup = local_motion_evidence(view, 10, 4, 24, 18, prefix.array())
    assert res is not None and res < 0.2
    assert lsup is not None and lsup < 0.15

    # Uncalibrated: rejected both without subjects and with a stray aligned subject inside the box.
    aligned = (NS(number=12, x=0.45, y=0.45, age_ms=260, views=b'', phase='texture_track'),)
    for subs in ((), aligned):
        uncal_clock = MoveClock([Move(number=81, name='sweep', prefixes=[prefix])])
        assert _run_clock(uncal_clock, frames, subjects=subs) == []
        assert uncal_clock.appearance['without_local_support'] >= 1
        assert uncal_clock.cooldown == {} and uncal_clock.next_probe == 0

    # Calibrated: strong independent support remains preserved without subjects.
    cal_prefix = prefix.model_copy(update={'verified': True})
    cal_move = Move(number=81, name='sweep', prefixes=[cal_prefix], residuals=[-80], recent_outcomes=[True])
    cal_clock = MoveClock([cal_move])
    hits = _run_clock(cal_clock, frames, subjects=())
    assert len(hits) == 1 and hits[0].validated is True
    assert cal_clock.cooldown[81] == hits[0].contact_ms


def test_uncalibrated_strong_static_bg_local_action_preserved_without_subjects():
    rng = np.random.default_rng(42)
    bg = cv2.GaussianBlur(rng.integers(30, 220, (112, 192, 3), dtype=np.uint8), (7, 7), 2)
    frames = []
    for i in range(6):
        im = bg.copy()
        if i <= 4:
            im[16:88, 40:136] = rng.integers(15, 240, (72, 96, 3), dtype=np.uint8)
        frames.append(im)
    view = sequence([(i * 60, feature(im)) for i, im in enumerate(frames[:5])], 1.0)
    assert view is not None
    prefix = _prefix_from_view(view, noise_std=10.0, threshold=0.18, verified=False)
    found = locate(view, prefix.array(), prefix.threshold)
    assert found is not None and motion_support(found[3], prefix.array()) >= max(0.15, prefix.threshold)

    res, lsup = local_motion_evidence(view, 10, 4, 24, 18, prefix.array())
    assert res == 1.0 and lsup is not None and lsup >= 0.15

    clock = MoveClock([Move(number=81, name='sweep', prefixes=[prefix])])
    hits = _run_clock(clock, frames, subjects=())
    assert len(hits) == 1 and hits[0].validated is False and hits[0].aligned_subject is None
    assert clock.cooldown[81] == hits[0].contact_ms
    assert clock.next_probe == hits[0].contact_ms + 4100


def test_uncalibrated_strong_coexisting_camera_pan_and_local_action_preserved_without_subjects():
    # Whole scene pans rigidly while a distinct local action occurs in a sub-region of the patch:
    # total patch energy residual drops below 0.65 because background inside the patch also panned,
    # yet template correlation comes from the local action (non-global support >= 0.15).
    rng = np.random.default_rng(55)
    canvas = cv2.GaussianBlur(rng.integers(0, 255, (160, 260, 3), dtype=np.uint8), (9, 9), 2.5)
    local_bursts = [rng.integers(10, 245, (44, 52, 3), dtype=np.uint8) for _ in range(5)]

    # Build template from the SAME local action on a static scene so the template encodes ONLY the local action.
    static_bg = canvas[:112, :192].copy()
    ref_frames = []
    for i in range(5):
        im = static_bg.copy()
        im[34:78, 70:122] = local_bursts[i]
        ref_frames.append(im)
    ref_view = sequence([(i * 60, feature(im)) for i, im in enumerate(ref_frames)], 1.0)
    assert ref_view is not None
    prefix = _prefix_from_view(ref_view, x=10, y=4, w=24, h=18, noise_std=6.0, threshold=0.16, verified=False)

    # Live clip: camera pans rigidly AND the local action fires in the center of the patch.
    live_frames = []
    for i in range(6):
        im = canvas[2 * i:2 * i + 112, 4 * i:4 * i + 192].copy()
        if i <= 4:
            im[34:78, 70:122] = local_bursts[i]
        live_frames.append(im)
    live_view = sequence([(i * 60, feature(im)) for i, im in enumerate(live_frames[:5])], 1.0)
    assert live_view is not None
    found = locate(live_view, prefix.array(), prefix.threshold)
    assert found is not None and (found[1], found[2]) == (10, 4)
    assert motion_support(found[3], prefix.array()) >= max(0.15, prefix.threshold)

    res, lsup = local_motion_evidence(live_view, 10, 4, 24, 18, prefix.array())
    assert res is not None and res < 0.65
    assert lsup is not None and lsup >= 0.15

    clock = MoveClock([Move(number=81, name='sweep', prefixes=[prefix])])
    hits = _run_clock(clock, live_frames, subjects=())
    assert len(hits) == 1 and hits[0].validated is False
    assert clock.cooldown[81] == hits[0].contact_ms


def test_local_motion_evidence_fails_closed_on_bad_template_or_non_finite_shift(monkeypatch):
    frames = _rigid_pan_frames()
    view = sequence([(i * 60, feature(im)) for i, im in enumerate(frames[:5])], 1.0)
    assert view is not None
    prefix = _prefix_from_view(view, noise_std=6.0, threshold=0.18, verified=False)

    assert local_motion_evidence(view, -1, 4, 24, 18, prefix.array()) == (None, None)
    assert local_motion_evidence(view, 10, 4, 24, 18, np.zeros((10, 10, 4), dtype=np.uint8)) == (None, None)
    nan_tmpl = prefix.array().astype(np.float32)
    nan_tmpl[0, 0, 1] = np.nan
    assert local_motion_evidence(view, 10, 4, 24, 18, nan_tmpl) == (None, None)

    monkeypatch.setattr(pm.cv2, 'phaseCorrelate', lambda _a, _b: ((float('nan'), 0.0), 0.0))
    assert local_motion_evidence(view, 10, 4, 24, 18, prefix.array()) == (None, None)
    clock = MoveClock([Move(number=81, name='sweep', prefixes=[prefix])])
    assert _run_clock(clock, frames, subjects=()) == []
    assert clock.cooldown == {} and clock.next_probe == 0


def _rigid_pan_variant(seed: int, dx: int, dy: int) -> list[np.ndarray]:
    rng = np.random.default_rng(seed)
    canvas = cv2.GaussianBlur(rng.integers(0, 255, (160, 260, 3), dtype=np.uint8), (11, 11), 3)
    xs, ys = max(0, -5 * dx), max(0, -5 * dy)
    return [canvas[ys + i * dy:ys + i * dy + 112, xs + i * dx:xs + i * dx + 192].copy() for i in range(6)]


@pytest.mark.parametrize(
    'seed, dx, dy',
    [
        (34, 4, 2),
        (15, 4, 2),
        (21, -4, -2),
        (7, 2, 0),
        (9, 0, 2),
        (11, 6, 4),
        (13, 2, -2),
    ],
)
def test_integer_rigid_pan_rejected_while_identical_patch_static_exterior_and_calibrated_preserved(seed, dx, dy):
    frames = _rigid_pan_variant(seed, dx, dy)
    view = sequence([(i * 60, feature(im)) for i, im in enumerate(frames[:5])], 1.0)
    assert view is not None
    prefix = _prefix_from_view(view, noise_std=6.0, threshold=0.18, verified=False)
    found = locate(view, prefix.array(), prefix.threshold)
    assert found is not None and (found[1], found[2]) == (10, 4)
    assert motion_support(found[3], prefix.array()) >= max(0.15, prefix.threshold)

    # Identical-patch static-exterior control: freeze exterior while keeping patch + filter support pixels verbatim.
    static_frames = []
    for im in frames:
        ctrl = frames[0].copy()
        ctrl[8:96, 32:144] = im[8:96, 32:144]
        static_frames.append(ctrl)
    static_view = sequence([(i * 60, feature(im)) for i, im in enumerate(static_frames[:5])], 1.0)
    assert static_view is not None
    assert np.array_equal(static_view[4:22, 10:34], found[3])

    # 1) Uncalibrated rigid pan: rejected with zero cooldown and zero next_probe.
    pan_clock = MoveClock([Move(number=81, name='sweep', prefixes=[prefix])])
    assert _run_clock(pan_clock, frames, subjects=()) == []
    assert pan_clock.cooldown == {} and pan_clock.next_probe == 0

    # 2) Uncalibrated identical-patch static-exterior control: preserved without subjects.
    static_clock = MoveClock([Move(number=81, name='sweep', prefixes=[prefix])])
    static_hits = _run_clock(static_clock, static_frames, subjects=())
    assert len(static_hits) == 1 and static_hits[0].frame == 105 and static_hits[0].peak_frame == 104
    assert static_hits[0].validated is False
    assert static_clock.cooldown == {81: 1660} and static_clock.next_probe == 5760

    # 3) Calibrated rigid pan: preserved by calibrated strong-support contract.
    cal_prefix = prefix.model_copy(update={'verified': True})
    cal_clock = MoveClock([Move(number=81, name='sweep', prefixes=[cal_prefix], residuals=[0], recent_outcomes=[True])])
    cal_hits = _run_clock(cal_clock, frames, subjects=())
    assert len(cal_hits) == 1 and cal_hits[0].frame == 105 and cal_hits[0].validated is True
    assert cal_clock.cooldown == {81: 1660} and cal_clock.next_probe == 0


def test_exterior_aligned_distinguishes_negative_to_positive_gain_from_bilinear_noise_shrinkage():
    rng = np.random.default_rng(77)
    n = 800
    v = rng.normal(0.0, 10.0, n)
    v -= v.mean()
    # Orthogonal component for constructing exact correlations.
    orth = rng.normal(0.0, 10.0, n)
    orth -= orth.mean()
    orth -= (orth @ v) / (v @ v) * v
    orth *= np.linalg.norm(v) / np.linalg.norm(orth)

    # Case 1: Genuine negative-to-positive correlation shift (-0.16 -> +0.14) with mild bilinear shrinkage (0.85x):
    # amplitude-restored centered energy still drops >15% -> must be recognized as aligned.
    a_real = -0.16 * v + np.sqrt(1.0 - 0.16 ** 2) * orth
    w_real = 0.85 * (0.14 * v + np.sqrt(1.0 - 0.14 ** 2) * orth)
    assert pm._exterior_aligned(a_real, v, w_real) is True

    # Case 2: Uncorrelated noise (0.0 -> +0.03) with strong bilinear shrinkage (0.50x):
    # raw MSE drops < 0.85 solely due to variance shrinkage -> amplitude-restored check must reject.
    a_noise = orth.copy()
    w_noise = 0.50 * (0.03 * v + np.sqrt(1.0 - 0.03 ** 2) * orth)
    assert pm._exterior_aligned(a_noise, v, w_noise) is False
