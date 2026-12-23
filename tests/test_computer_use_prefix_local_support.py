"""Regressions ensuring historically validated prefixes still require live local visual support."""
from __future__ import annotations

from types import SimpleNamespace as NS

import cv2
import numpy as np
import pytest

from src.computer_use.realtime import prefix_match as pm
from src.computer_use.realtime.move_clock import Move, MoveClock, Prefix, has_local_prefix_support
from src.computer_use.realtime.prefix_match import feature, local_motion_residual, locate, motion_support, sequence
from src.computer_use.realtime.subject_tracks import Subjects
from src.computer_use.realtime.trajectory import Trajectories


def _synthetic_clip(seed: int = 42) -> tuple[list[np.ndarray], np.ndarray]:
    """Six 60ms-spaced BGR frames with a distinct motion burst ending on frame 4 (t=240ms)."""
    rng = np.random.default_rng(seed)
    base = rng.integers(40, 210, (112, 192, 3), dtype=np.uint8)
    frames = []
    for i in range(6):
        frame = base.copy()
        if i <= 4:
            frame[20:92, 40:152] = rng.integers(20, 235, (72, 112, 3), dtype=np.uint8)
        frames.append(frame)
    history = [(i * 60, feature(frames[i])) for i in range(5)]
    view = sequence(history, 1.0)
    assert view is not None
    return frames, view


def _calibrated_prefix(
    view: np.ndarray, *, alpha: float, noise_std: float = 35.0, threshold: float = 0.125,
    lead_ms: int = 520, verified: bool = True, source: str = 'clip:motion:1:5',
) -> tuple[Prefix, float, float]:
    """Build a Prefix at GRID region [10:34, 4:22] with controlled motion_support."""
    patch = view[4:22, 10:34].copy().astype(np.float32)
    rng = np.random.default_rng(19)
    tmpl = patch.copy()
    tmpl[:, :, 0] = (1.0 - alpha) * patch[:, :, 0] + alpha * patch[:, :, 1] + rng.normal(0, noise_std, patch.shape[:2])
    tmpl[:, :, 1] = patch[:, :, 1] + rng.normal(0, noise_std, patch.shape[:2])
    tmpl[:, :, 2] = patch[:, :, 2] + rng.normal(0, noise_std, patch.shape[:2])
    tmpl = np.clip(tmpl, 0, 255).astype(np.uint8)
    tmpl[:, :, 3] = np.clip(
        128.0 + 1.5 * (tmpl[:, :, 2].astype(np.float32) - tmpl[:, :, 0].astype(np.float32)), 0, 255,
    ).astype(np.uint8)
    found = locate(view, tmpl, threshold)
    assert found is not None
    score, support = float(found[0]), float(motion_support(found[3], tmpl))
    prefix = Prefix(
        source=source, width=tmpl.shape[1], height=tmpl.shape[0], lead_ms=lead_ms,
        threshold=threshold, verified=verified, features=tmpl.tobytes().hex(),
    )
    return prefix, score, support


def _validated_move(prefixes: list[Prefix], *, number: int = 96) -> Move:
    return Move(number=number, name='arc_sweep', prefixes=prefixes, residuals=[-120], recent_outcomes=[True])


def _run_clock(clock: MoveClock, frames: list[np.ndarray], *, subjects=(), start_ms: int = 1000):
    hits = []
    for i, bgr in enumerate(frames):
        forecast = clock.observe(100 + i, start_ms + i * 60, 1, bgr, subjects, ())
        if forecast is not None:
            hits.append(forecast)
    return hits


@pytest.mark.parametrize(
    'support, threshold, aligned, local_residual, expected',
    [
        (0.0799, 0.05, 8, 1.0, False),
        (0.08, 0.1269, 8, 1.0, True),
        (0.0955, 0.1269, 82, 0.6089, False),
        (0.0955, 0.1269, 82, 0.6499, False),
        (0.0955, 0.1269, 82, 0.65, True),
        (0.0973, 0.1269, 30, 0.9659, True),
        (0.0825, 0.1269, None, 1.0, False),
        (0.0964, 0.1269, None, 1.0, False),
        (0.1499, 0.1269, None, 1.0, False),
        (0.15, 0.1269, None, 0.0, True),
        (0.20, 0.25, None, 1.0, False),
        (0.25, 0.25, None, 0.0, True),
    ],
)
def test_has_local_prefix_support_boundaries(support, threshold, aligned, local_residual, expected):
    assert has_local_prefix_support(support, threshold, aligned, local_residual) is expected


@pytest.mark.parametrize(
    'name, subjects',
    [
        ('no_subjects', ()),
        ('outside_region', (NS(number=8, x=0.05, y=0.05, age_ms=400, views=b'', phase='sustained'),)),
        ('too_young_subject', (NS(number=8, x=0.45, y=0.45, age_ms=90, views=b'', phase='acquiring'),)),
    ],
)
def test_validated_weak_prefix_cannot_bypass_local_support_without_aligned_subject(name, subjects):
    frames, view = _synthetic_clip()
    prefix, _score, support = _calibrated_prefix(view, alpha=0.75, threshold=0.125, verified=True)
    assert 0.08 <= support < 0.15

    move = _validated_move([prefix])
    assert move.validated is True
    clock = MoveClock([move])
    hits = _run_clock(clock, frames, subjects=subjects)

    assert hits == [], name
    assert clock.appearance['without_local_support'] >= 1, name
    assert move.number not in clock.cooldown, name
    assert clock.next_probe == 0, name


def test_validated_prefix_below_min_submotion_rejected_even_with_aligned_subject():
    frames, view = _synthetic_clip()
    prefix, _score, support = _calibrated_prefix(view, alpha=0.85, threshold=0.125, verified=True)
    assert 0.0 < support < 0.08

    move = _validated_move([prefix])
    assert move.validated is True
    aligned_subject = (NS(number=8, x=0.45, y=0.45, age_ms=400, views=b'', phase='sustained'),)
    clock = MoveClock([move])
    hits = _run_clock(clock, frames, subjects=aligned_subject)

    assert hits == []
    assert clock.appearance['without_local_support'] >= 1
    assert move.number not in clock.cooldown


def test_validated_weak_prefix_preserved_with_aligned_subject_and_normal_cooldown():
    frames, view = _synthetic_clip()
    prefix, _score, support = _calibrated_prefix(view, alpha=0.75, threshold=0.125, verified=True)
    assert 0.08 <= support < 0.15

    move = _validated_move([prefix])
    aligned_subject = (NS(number=8, x=0.45, y=0.45, age_ms=400, views=b'', phase='sustained'),)
    clock = MoveClock([move])
    # Validated match with genuine local support must still fire even while unvalidated probes are throttled.
    clock.segment = 1
    clock.next_probe = 5000
    hits = _run_clock(clock, frames, subjects=aligned_subject)

    assert len(hits) == 1
    hit = hits[0]
    assert hit.move == move.number and hit.validated is True
    assert hit.aligned_subject == 8
    assert 0.08 <= hit.motion_support < 0.15
    assert clock.cooldown[move.number] == hit.contact_ms
    assert clock.next_probe == 5000

    # While still inside the recorded cooldown window (peak at 1560 <= contact_ms 1640), must not fire again.
    clock.history.clear()
    clock.peaks.clear()
    assert hit.ms + 20 + 240 <= hit.contact_ms
    assert _run_clock(clock, frames, subjects=aligned_subject, start_ms=hit.ms + 20) == []

    # After cooldown expires (> contact_ms), the same validated move with aligned subject fires normally again.
    clock.history.clear()
    clock.peaks.clear()
    after_cooldown = _run_clock(clock, frames, subjects=aligned_subject, start_ms=hit.contact_ms + 60)
    assert len(after_cooldown) == 1 and after_cooldown[0].validated is True


def test_validated_prefix_with_strong_independent_support_preserved_without_subjects():
    frames, view = _synthetic_clip()
    prefix, _score, support = _calibrated_prefix(view, alpha=0.0, noise_std=20.0, threshold=0.125, verified=True)
    assert support >= max(0.15, prefix.threshold)

    move = _validated_move([prefix])
    clock = MoveClock([move])
    hits = _run_clock(clock, frames, subjects=())

    assert len(hits) == 1
    hit = hits[0]
    assert hit.move == move.number and hit.validated is True
    assert hit.aligned_subject is None
    assert hit.motion_support >= max(0.15, prefix.threshold)
    assert clock.cooldown[move.number] == hit.contact_ms
    assert clock.next_probe == 0


def test_unsupported_validated_prefix_does_not_shadow_supported_unvalidated_prefix():
    frames, view = _synthetic_clip()
    weak_verified, _s1, sup1 = _calibrated_prefix(
        view, alpha=0.75, threshold=0.125, verified=True, source='clip:motion:weak:verified',
    )
    strong_unverified, _s2, sup2 = _calibrated_prefix(
        view, alpha=0.0, noise_std=20.0, threshold=0.125, verified=False, source='clip:motion:strong:unverified',
    )
    assert 0.08 <= sup1 < 0.15 and sup2 >= 0.15

    move = _validated_move([weak_verified, strong_unverified])
    clock = MoveClock([move])
    hits = _run_clock(clock, frames, subjects=())

    assert len(hits) == 1
    assert hits[0].source == 'clip:motion:strong:unverified'
    assert hits[0].validated is False
    assert clock.appearance['without_local_support'] >= 1


def _rigid_pan_clip(seed: int = 99) -> tuple[list[np.ndarray], np.ndarray]:
    """Six 60ms-spaced frames of pure rigid scene translation (camera pan / forward walk)."""
    rng = np.random.default_rng(seed)
    canvas = cv2.GaussianBlur(rng.integers(0, 255, (160, 260, 3), dtype=np.uint8), (11, 11), 3)
    frames = [canvas[i * 2:i * 2 + 112, i * 4:i * 4 + 192].copy() for i in range(6)]
    history = [(i * 60, feature(frames[i])) for i in range(5)]
    view = sequence(history, 1.0)
    assert view is not None
    return frames, view


def test_local_motion_residual_separates_rigid_scene_shift_from_local_action():
    _local_frames, local_view = _synthetic_clip()
    assert local_motion_residual(local_view, 10, 4, 24, 18) == 1.0

    _pan_frames, pan_view = _rigid_pan_clip()
    assert local_motion_residual(pan_view, 10, 4, 24, 18) < 0.2
    # Full-screen prefix (no exterior) under rigid pan also reports low non-global residual.
    assert local_motion_residual(pan_view, 0, 0, 48, 28) < 0.2


def test_rigid_scene_pan_weak_prefix_rejected_even_with_aligned_subject_while_strong_preserved():
    frames, view = _rigid_pan_clip()
    weak_prefix, _s1, sup1 = _calibrated_prefix(
        view, alpha=0.75, noise_std=25.0, threshold=0.125, verified=True, source='clip:motion:pan_weak',
    )
    assert 0.08 <= sup1 < 0.15

    aligned_subject = (NS(number=82, x=0.45, y=0.45, age_ms=220, views=b'', phase='sustained'),)
    weak_clock = MoveClock([_validated_move([weak_prefix])])
    assert _run_clock(weak_clock, frames, subjects=aligned_subject) == []
    assert weak_clock.appearance['without_local_support'] >= 1
    assert 96 not in weak_clock.cooldown

    # Strong independent phase-ordered submotion still succeeds even during global camera motion.
    strong_prefix, _s2, sup2 = _calibrated_prefix(
        view, alpha=0.0, noise_std=5.0, threshold=0.125, verified=True, source='clip:motion:pan_strong',
    )
    assert sup2 >= max(0.15, strong_prefix.threshold)
    strong_clock = MoveClock([_validated_move([strong_prefix])])
    hits = _run_clock(strong_clock, frames, subjects=aligned_subject)
    assert len(hits) == 1 and hits[0].validated is True


def test_has_local_prefix_support_fails_closed_on_missing_or_non_finite_values():
    # Omitting local_residual must not silently default to 1.0 in the weak-support regime.
    assert has_local_prefix_support(0.09, 0.125, 8) is False
    for bad in (None, float('nan'), float('inf'), float('-inf')):
        assert has_local_prefix_support(0.09, 0.125, 8, bad) is False
    assert has_local_prefix_support(float('nan'), 0.125, 8, 1.0) is False
    assert has_local_prefix_support(float('inf'), 0.125, None, None) is False
    assert has_local_prefix_support(0.16, float('nan'), 8, 1.0) is False
    # Strong independent support still passes without needing a residual measurement.
    assert has_local_prefix_support(0.16, 0.125, None) is True
    assert has_local_prefix_support(0.16, 0.125, None, None) is True


def test_local_motion_residual_returns_none_on_invalid_or_non_finite_inputs(monkeypatch):
    _frames, view = _synthetic_clip()
    assert local_motion_residual(None, 10, 4, 24, 18) is None
    assert local_motion_residual(view, 10, 4, 0, 18) is None
    assert local_motion_residual(view, 10, 4, 60, 18) is None

    nan_view = view.astype(np.float32)
    nan_view[0, 0, 1] = np.nan
    assert local_motion_residual(nan_view, 10, 4, 24, 18) is None

    inf_view = view.astype(np.float32)
    inf_view[5, 12, 2] = np.inf
    assert local_motion_residual(inf_view, 10, 4, 24, 18) is None

    # Non-finite phaseCorrelate shift must fail closed (None), never returning 1.0.
    _pan_frames, pan_view = _rigid_pan_clip()
    monkeypatch.setattr(pm.cv2, 'phaseCorrelate', lambda _a, _b: ((float('nan'), 0.0), 0.0))
    assert local_motion_residual(pan_view, 10, 4, 24, 18) is None

    # End-to-end: MoveClock rejects weak prefix when residual measurement returns None.
    prefix, _score, support = _calibrated_prefix(view, alpha=0.75, threshold=0.125, verified=True)
    assert 0.08 <= support < 0.15
    monkeypatch.setattr('src.computer_use.realtime.move_clock.local_motion_residual', lambda *args: None)
    aligned = (NS(number=8, x=0.45, y=0.45, age_ms=400, views=b'', phase='sustained'),)
    clock = MoveClock([_validated_move([prefix])])
    assert _run_clock(clock, _frames, subjects=aligned) == []
    assert clock.appearance['without_local_support'] >= 1
    assert 96 not in clock.cooldown and clock.next_probe == 0


def _low_contrast_exterior_pan_frames(gain: float) -> list[np.ndarray]:
    """Rigid pan with fixed central contrast, variable far-exterior contrast, and pre-roll local cue."""
    rng = np.random.default_rng(99)
    canvas = cv2.GaussianBlur(rng.integers(0, 255, (160, 260, 3), dtype=np.uint8), (11, 11), 3)
    weight = np.full((160, 260), 0.30, np.float32)
    weight[24:88, 58:138] = 1.0
    weight = cv2.GaussianBlur(weight, (13, 13), 3)
    weight[:, :28] = gain
    weight[:, 166:] = gain
    scaled = np.clip(128.0 + (canvas.astype(np.float32) - 128.0) * weight[:, :, None] * 2.0, 0, 255).astype(np.uint8)
    pan = [scaled[2 * i:2 * i + 112, 4 * i:4 * i + 192].copy() for i in range(6)]
    pre = pan[0].copy()
    pre[48:64, 88:104] = pan[0][48:64, 94:110]
    return [pre, *pan]


@pytest.mark.parametrize('gain', [0.20, 0.30, 0.40, 0.50, 1.0])
def test_low_contrast_exterior_rigid_pan_rejected_for_calibrated_and_uncalibrated_clocks(gain):
    frames = _low_contrast_exterior_pan_frames(gain)
    view = sequence([(i * 60, feature(im)) for i, im in enumerate(frames[1:6])], 1.0)
    assert view is not None
    prefix, _score, support = _calibrated_prefix(view, alpha=0.70, noise_std=38.0, threshold=0.125, verified=True)
    assert 0.08 <= support < 0.15
    residual = local_motion_residual(view, 10, 4, 24, 18)
    assert residual is not None and residual < 0.2

    traj, tracker = Trajectories(), Subjects()
    clocks = {
        True: MoveClock([_validated_move([prefix])]),
        False: MoveClock([Move(number=96, name='arc_sweep', prefixes=[prefix.model_copy(update={'verified': False})],
                               residuals=[-120], recent_outcomes=[False])]),
    }
    saw_aligned = False
    for i, im in enumerate(frames):
        ms = 940 + i * 60
        motion = traj.observe(im, ms)
        subjects = tracker.observe(im, motion, ms)
        if i == 5:
            saw_aligned = any(t.age_ms >= 120 and 0.208 <= t.x <= 0.708 and 0.143 <= t.y <= 0.786 for t in subjects)
        for clock in clocks.values():
            assert clock.observe(99 + i, ms, 1, im, subjects) is None
    assert saw_aligned is True
    for clock in clocks.values():
        assert clock.cooldown == {}
        assert clock.next_probe == 0


def test_local_motion_residual_preserves_static_textured_and_noisy_backgrounds_and_rejects_flat_rigid():
    rng = np.random.default_rng(7)
    bg = cv2.GaussianBlur(rng.integers(20, 230, (112, 192, 3), dtype=np.uint8), (7, 7), 2)
    obj = cv2.GaussianBlur(rng.integers(0, 255, (48, 48, 3), dtype=np.uint8), (5, 5), 1)

    # Low-contrast static textured background with JPEG compression + rigidly translating local object.
    bg_low = np.clip(128.0 + (bg.astype(np.float32) - 128.0) * 0.25, 0, 255).astype(np.uint8)
    jpg_frames = []
    for i in range(6):
        frame = bg_low.copy()
        if i <= 4:
            frame[30:78, 56 + i * 6:104 + i * 6] = obj
        ok, buf = cv2.imencode('.jpg', frame, [int(cv2.IMWRITE_JPEG_QUALITY), 75])
        assert ok
        jpg_frames.append(cv2.imdecode(buf, cv2.IMREAD_COLOR))
    jpg_view = sequence([(i * 60, feature(im)) for i, im in enumerate(jpg_frames[:5])], 1.0)
    assert jpg_view is not None
    assert local_motion_residual(jpg_view, 10, 4, 24, 18) == 1.0

    # End-to-end: genuine weak local target on static low-contrast background still fires (calibrated & uncalibrated).
    prefix, _score, support = _calibrated_prefix(jpg_view, alpha=0.72, noise_std=32.0, threshold=0.125, verified=True)
    assert 0.08 <= support < 0.15
    aligned = (NS(number=12, x=0.45, y=0.45, age_ms=240, views=b'', phase='texture_track'),)
    cal_hits = _run_clock(MoveClock([_validated_move([prefix])]), jpg_frames, subjects=aligned)
    assert len(cal_hits) == 1 and cal_hits[0].validated is True
    uncal_clock = MoveClock([Move(number=96, name='arc_sweep', prefixes=[prefix.model_copy(update={'verified': False})],
                                  residuals=[-120], recent_outcomes=[False])])
    uncal_hits = _run_clock(uncal_clock, jpg_frames, subjects=aligned)
    assert len(uncal_hits) == 1 and uncal_hits[0].validated is False
    assert uncal_clock.cooldown[96] == uncal_hits[0].contact_ms
    assert uncal_clock.next_probe == uncal_hits[0].contact_ms + 4100

    # Static flat background + i.i.d. sensor noise: interpolation smoothing must not count as exterior alignment.
    noisy_frames = []
    for i in range(5):
        frame = np.clip(128.0 + rng.normal(0.0, 2.0, (112, 192, 3)), 0, 255).astype(np.uint8)
        frame[30:78, 56 + i * 5:104 + i * 5] = obj
        noisy_frames.append(frame)
    noisy_view = sequence([(i * 60, feature(im)) for i, im in enumerate(noisy_frames)], 1.0)
    assert noisy_view is not None
    assert local_motion_residual(noisy_view, 10, 4, 24, 18) == 1.0

    # Completely featureless flat exterior provides no static-camera proof for a pure rigid translation.
    flat_rigid = []
    for i in range(5):
        frame = np.full((112, 192, 3), 128, dtype=np.uint8)
        frame[30:78, 56 + i * 6:104 + i * 6] = obj
        flat_rigid.append(frame)
    flat_view = sequence([(i * 60, feature(im)) for i, im in enumerate(flat_rigid)], 1.0)
    assert flat_view is not None
    flat_res = local_motion_residual(flat_view, 10, 4, 24, 18)
    assert flat_res is not None and flat_res < 0.2
