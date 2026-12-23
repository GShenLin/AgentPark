"""Deterministic regressions for geometric correspondence and bounds in local_motion_residual."""
from __future__ import annotations

from types import SimpleNamespace as NS

import cv2
import numpy as np
import pytest

from src.computer_use.realtime import prefix_match as pm
from src.computer_use.realtime.move_clock import Move, MoveClock, Prefix
from src.computer_use.realtime.prefix_match import feature, local_motion_residual, locate, motion_support, sequence
from src.computer_use.realtime.subject_tracks import Subjects
from src.computer_use.realtime.trajectory import Trajectories


def _pan_with_new_edge_frames(edge_contrast: float | None, *, reverse: bool = False) -> list[np.ndarray]:
    """Rigid pan with low-contrast exterior, optional high-contrast newly-entered FOV edge, and pre-roll cue."""
    rng = np.random.default_rng(99)
    canvas = cv2.GaussianBlur(rng.integers(0, 255, (160, 260, 3), dtype=np.uint8), (11, 11), 3)
    weight = np.full((160, 260), 0.30, np.float32)
    weight[24:88, 58:138] = 1.0
    weight = cv2.GaussianBlur(weight, (13, 13), 3)
    weight[:, :28] = 0.30
    weight[:, 166:] = 0.30
    scaled = np.clip(128.0 + (canvas.astype(np.float32) - 128.0) * weight[:, :, None] * 2.0, 0, 255).astype(np.uint8)
    pan = [scaled[2 * i:2 * i + 112, 4 * i:4 * i + 192].copy() for i in range(6)]
    if edge_contrast is not None:
        yy, xx = np.mgrid[:160, :40]
        checker = 128.0 + edge_contrast * (2.0 * ((xx // 8 + yy // 8) % 2) - 1.0)
        edge = np.repeat(checker[:, :, None], 3, axis=2).astype(np.uint8)
        for i, im in enumerate(pan):
            if i:
                im[:, -4 * i:] = edge[2 * i:2 * i + 112, :4 * i]
    pre = pan[0].copy()
    pre[48:64, 88:104] = pan[0][48:64, 94:110]
    frames = [pre, *pan]
    if reverse:
        frames = [im[::-1, ::-1].copy() for im in frames]
    return frames


def _weak_prefix(view: np.ndarray, *, x: int = 10, y: int = 4, w: int = 24, h: int = 18, alpha: float = 0.70, noise_std: float = 38.0) -> Prefix:
    patch = view[y:y + h, x:x + w].astype(np.float32)
    rng = np.random.default_rng(19)
    tmpl = patch.copy()
    for c in (0, 1, 2):
        base = (1.0 - alpha) * patch[:, :, 0] + alpha * patch[:, :, 1] if c == 0 else patch[:, :, c]
        tmpl[:, :, c] = base + rng.normal(0.0, noise_std, patch.shape[:2])
    tmpl = np.clip(tmpl, 0, 255).astype(np.uint8)
    tmpl[:, :, 3] = np.clip(128.0 + 1.5 * (tmpl[:, :, 2].astype(np.float32) - tmpl[:, :, 0].astype(np.float32)), 0, 255).astype(np.uint8)
    return Prefix(source='synthetic:edge_pan', width=w, height=h, lead_ms=520, threshold=0.125, verified=True, features=tmpl.tobytes().hex())


@pytest.mark.parametrize(
    'x, y, w, h',
    [
        (-1, 4, 24, 18),
        (10, -1, 24, 18),
        (-3, -2, 10, 10),
        (25, 4, 24, 18),
        (10, 11, 24, 18),
        (48, 0, 4, 4),
        (0, 28, 4, 4),
        (10, 4, 0, 18),
        (10, 4, 24, -1),
    ],
)
def test_local_motion_residual_rejects_out_of_bounds_boxes_without_clamping(x, y, w, h):
    frames = _pan_with_new_edge_frames(None)
    view = sequence([(i * 60, feature(im)) for i, im in enumerate(frames[1:6])], 1.0)
    assert view is not None
    assert local_motion_residual(view, x, y, w, h) is None


@pytest.mark.parametrize(
    'x, y, w, h',
    [
        (0, 0, 24, 18),
        (24, 0, 24, 18),
        (0, 10, 24, 18),
        (24, 10, 24, 18),
        (0, 0, 48, 28),
    ],
)
def test_local_motion_residual_accepts_exact_edge_touching_and_full_frame_boxes(x, y, w, h):
    pan_frames = _pan_with_new_edge_frames(95.0)
    pan_view = sequence([(i * 60, feature(im)) for i, im in enumerate(pan_frames[1:6])], 1.0)
    assert pan_view is not None
    res = local_motion_residual(pan_view, x, y, w, h)
    assert res is not None and res < 0.2


@pytest.mark.parametrize('edge_contrast', [None, 30.0, 40.0, 95.0, 115.0])
@pytest.mark.parametrize('reverse', [False, True])
def test_new_fov_edge_texture_during_rigid_pan_rejected_both_directions_and_calibrations(edge_contrast, reverse):
    frames = _pan_with_new_edge_frames(edge_contrast, reverse=reverse)
    view = sequence([(i * 60, feature(im)) for i, im in enumerate(frames[1:6])], 1.0)
    assert view is not None
    x0, y0 = (14, 6) if reverse else (10, 4)
    if reverse:
        fwd_view = sequence([(i * 60, feature(im)) for i, im in enumerate(_pan_with_new_edge_frames(None)[1:6])], 1.0)
        assert fwd_view is not None
        fwd_prefix = _weak_prefix(fwd_view, x=10, y=4)
        flipped = np.ascontiguousarray(fwd_prefix.array()[::-1, ::-1])
        prefix = fwd_prefix.model_copy(update={'features': flipped.tobytes().hex()})
    else:
        prefix = _weak_prefix(view, x=x0, y=y0)
    found = locate(view, prefix.array(), prefix.threshold)
    assert found is not None and (found[1], found[2]) == (x0, y0)
    sup = motion_support(found[3], prefix.array())
    assert 0.08 <= sup < 0.15

    res = local_motion_residual(view, x0, y0, 24, 18)
    assert res is not None and res < 0.2

    traj, tracker = Trajectories(), Subjects()
    clocks = {
        True: MoveClock([Move(number=1, name='sample', prefixes=[prefix], residuals=[-120], recent_outcomes=[True])]),
        False: MoveClock([Move(number=1, name='sample', prefixes=[prefix.model_copy(update={'verified': False})], residuals=[-120], recent_outcomes=[False])]),
    }
    saw_aligned = False
    left_n, right_n = x0 / 48.0, (x0 + 24) / 48.0
    top_n, bottom_n = y0 / 28.0, (y0 + 18) / 28.0
    for i, im in enumerate(frames):
        ms = 940 + i * 60
        subjects = tracker.observe(im, traj.observe(im, ms), ms)
        if i == 5:
            saw_aligned = any(t.age_ms >= 120 and left_n <= t.x <= right_n and top_n <= t.y <= bottom_n for t in subjects)
        for clock in clocks.values():
            assert clock.observe(99 + i, ms, 1, im, subjects) is None
    assert saw_aligned is True
    for clock in clocks.values():
        assert clock.cooldown == {}
        assert clock.next_probe == 0


def test_target_exiting_patch_on_static_low_contrast_background_is_not_mistaken_for_exterior_pan():
    rng = np.random.default_rng(7)
    bg = cv2.GaussianBlur(rng.integers(20, 230, (112, 192, 3), dtype=np.uint8), (7, 7), 2)
    bg_low = np.clip(128.0 + (bg.astype(np.float32) - 128.0) * 0.15, 0, 255).astype(np.uint8)
    obj = cv2.GaussianBlur(rng.integers(0, 255, (56, 56, 3), dtype=np.uint8), (5, 5), 1)
    # In step 0 (t=0->120) and step 1 (t=120->240), target shifts from strictly inside patch [40..136]
    # out past the right boundary into exterior while the background stays strictly static.
    f0 = bg_low.copy(); f0[24:80, 76:132] = obj
    f1 = bg_low.copy(); f1[24:80, 88:144] = obj
    # Re-center step 1 back from inside patch exiting upward so neither step has exterior-only translation.
    f2 = bg_low.copy(); f2[8:64, 76:132] = obj
    view = sequence([(0, feature(f0)), (120, feature(f1)), (240, feature(f2))], 1.0)
    assert view is not None
    assert local_motion_residual(view, 10, 4, 24, 18) == 1.0


def test_insufficient_valid_overlap_returns_none_and_never_fabricates_full_residual(monkeypatch):
    frames = _pan_with_new_edge_frames(None)
    view = sequence([(i * 60, feature(im)) for i, im in enumerate(frames[1:6])], 1.0)
    assert view is not None

    # Huge shift leaves < 50% valid patch overlap -> must return None (never 1.0).
    monkeypatch.setattr(pm.cv2, 'phaseCorrelate', lambda _a, _b: ((30.0, 0.0), 0.01))
    assert local_motion_residual(view, 10, 4, 24, 18) is None

    # Shift leaves >= 50% patch overlap on corner box (0,0,24,18) only if exterior overlap collapses -> still None.
    monkeypatch.setattr(pm.cv2, 'phaseCorrelate', lambda _a, _b: ((-22.0, -14.0), 0.01))
    assert local_motion_residual(view, 0, 0, 24, 18) is None

    # End-to-end MoveClock rejects weak prefix when shift lacks valid correspondence.
    prefix = _weak_prefix(view, x=10, y=4)
    move = Move(number=1, name='sample', prefixes=[prefix], residuals=[-120], recent_outcomes=[True])
    clock = MoveClock([move])
    aligned = (NS(number=5, x=0.45, y=0.45, age_ms=300, views=b'', phase='texture_track'),)
    for i, im in enumerate(frames[1:]):
        assert clock.observe(100 + i, 1000 + i * 60, 1, im, aligned) is None
    assert clock.cooldown == {} and clock.next_probe == 0


def test_strong_independent_support_and_static_noisy_local_action_still_preserved():
    # Strong independent support survives even during high-contrast new-edge rigid pan.
    pan_frames = _pan_with_new_edge_frames(115.0)
    pan_view = sequence([(i * 60, feature(im)) for i, im in enumerate(pan_frames[1:6])], 1.0)
    assert pan_view is not None
    strong = _weak_prefix(pan_view, x=10, y=4, alpha=0.0, noise_std=5.0)
    found = locate(pan_view, strong.array(), strong.threshold)
    assert found is not None and motion_support(found[3], strong.array()) >= max(0.15, strong.threshold)
    clock = MoveClock([Move(number=1, name='sample', prefixes=[strong], residuals=[-120], recent_outcomes=[True])])
    hits = [
        hit
        for i, im in enumerate(pan_frames[1:])
        if (hit := clock.observe(100 + i, 1000 + i * 60, 1, im, ())) is not None
    ]
    assert len(hits) == 1 and hits[0].validated is True
    assert clock.cooldown[1] == hits[0].contact_ms

    # Genuine local weak action on a static textured background with JPEG noise preserves both calibrations + cooldowns.
    rng = np.random.default_rng(13)
    bg = cv2.GaussianBlur(rng.integers(30, 220, (112, 192, 3), dtype=np.uint8), (7, 7), 2)
    local_frames = []
    for i in range(6):
        im = bg.copy()
        if i <= 4:
            im[20:92, 40:152] = rng.integers(20, 235, (72, 112, 3), dtype=np.uint8)
        ok, buf = cv2.imencode('.jpg', im, [int(cv2.IMWRITE_JPEG_QUALITY), 80])
        assert ok
        local_frames.append(cv2.imdecode(buf, cv2.IMREAD_COLOR))
    local_view = sequence([(i * 60, feature(im)) for i, im in enumerate(local_frames[:5])], 1.0)
    assert local_view is not None
    assert local_motion_residual(local_view, 10, 4, 24, 18) == 1.0

    weak = _weak_prefix(local_view, x=10, y=4, alpha=0.78, noise_std=36.0)
    found_w = locate(local_view, weak.array(), weak.threshold)
    assert found_w is not None and 0.08 <= motion_support(found_w[3], weak.array()) < 0.15
    aligned = (NS(number=9, x=0.45, y=0.45, age_ms=260, views=b'', phase='texture_track'),)
    for valid in (True, False):
        mv = Move(number=1, name='sample', prefixes=[weak.model_copy(update={'verified': valid})],
                  residuals=[-120], recent_outcomes=[valid])
        c = MoveClock([mv])
        out = [h for i, im in enumerate(local_frames) if (h := c.observe(100 + i, 1000 + i * 60, 1, im, aligned)) is not None]
        assert len(out) == 1 and out[0].validated is valid
        assert c.cooldown[1] == out[0].contact_ms
        assert c.next_probe == (0 if valid else out[0].contact_ms + 4100)


def _pan_with_irregular_block_edge(seed: int, *, contrast: float = 115.0, reverse: bool = False) -> list[np.ndarray]:
    """Rigid pan with low-contrast exterior and irregular high-contrast blocks entering the FOV border."""
    frames = _pan_with_new_edge_frames(None, reverse=False)
    rng = np.random.default_rng(seed)
    bh, bw = rng.integers(1, 25, 2)
    yy, xx = np.mgrid[:160, :40]
    blocks = rng.integers(0, 2, (160 // bh + 1, 40 // bw + 1))[yy // bh, xx // bw]
    pat = 128.0 + contrast * (2.0 * blocks - 1.0)
    edge = np.repeat(pat[:, :, None], 3, axis=2).astype(np.uint8)
    for i, im in enumerate(frames[1:]):
        if i:
            im[:, -4 * i:] = edge[2 * i:2 * i + 112, :4 * i]
    if reverse:
        frames = [im[::-1, ::-1].copy() for im in frames]
    return frames


@pytest.mark.parametrize('seed', [2, 3, 11, 436, 490, 550])
@pytest.mark.parametrize('reverse', [False, True])
def test_irregular_new_edge_blocks_during_rigid_pan_do_not_corrupt_shift_or_emit(seed, reverse):
    frames = _pan_with_irregular_block_edge(seed, reverse=reverse)
    view = sequence([(i * 60, feature(im)) for i, im in enumerate(frames[1:6])], 1.0)
    assert view is not None
    x0, y0 = (14, 6) if reverse else (10, 4)

    # Confirm raw unwindowed phaseCorrelate is indeed polluted on at least one step for these seeds.
    true_dx, true_dy = (2.0, 1.0) if reverse else (-2.0, -1.0)
    raw_errs = []
    for k in (0, 1):
        (dx, dy), _ = cv2.phaseCorrelate(view[:, :, k].astype(np.float32), view[:, :, k + 1].astype(np.float32))
        raw_errs.append(max(abs(dx - true_dx), abs(dy - true_dy)))
    assert max(raw_errs) > 0.5

    res = local_motion_residual(view, x0, y0, 24, 18)
    assert res is not None and res < 0.1
    # Edge-touching and full-frame boxes remain accurately explained too.
    for bx, by, bw, bh in ((0, 0, 24, 18), (24, 10, 24, 18), (0, 0, 48, 28)):
        edge_res = local_motion_residual(view, bx, by, bw, bh)
        assert edge_res is not None and edge_res < 0.15

    # End-to-end calibrated and uncalibrated weak prefix clocks must not emit or set cooldown/probe.
    if not reverse and seed in (2, 3, 11):
        base_view = sequence([(i * 60, feature(im)) for i, im in enumerate(_pan_with_new_edge_frames(None)[1:6])], 1.0)
        assert base_view is not None
        prefix = _weak_prefix(base_view, x=10, y=4)
        traj, tracker = Trajectories(), Subjects()
        clocks = {
            True: MoveClock([Move(number=1, name='sample', prefixes=[prefix], residuals=[-120], recent_outcomes=[True])]),
            False: MoveClock([Move(number=1, name='sample', prefixes=[prefix.model_copy(update={'verified': False})], residuals=[-120], recent_outcomes=[False])]),
        }
        for i, im in enumerate(frames):
            ms = 940 + i * 60
            subjects = tracker.observe(im, traj.observe(im, ms), ms)
            for clock in clocks.values():
                assert clock.observe(99 + i, ms, 1, im, subjects) is None
        for clock in clocks.values():
            assert clock.cooldown == {} and clock.next_probe == 0


def test_low_phase_response_does_not_reject_real_local_action_and_iid_noise_never_false_aligns(monkeypatch):
    rng = np.random.default_rng(7)
    bg = cv2.GaussianBlur(rng.integers(20, 230, (112, 192, 3), dtype=np.uint8), (7, 7), 2)
    obj = cv2.GaussianBlur(rng.integers(0, 255, (48, 48, 3), dtype=np.uint8), (5, 5), 1)
    local_frames = []
    for i in range(5):
        im = bg.copy()
        im[30:78, 56 + i * 5:104 + i * 5] = obj
        local_frames.append(im)
    local_view = sequence([(i * 60, feature(im)) for i, im in enumerate(local_frames)], 1.0)
    assert local_view is not None

    # Even with tiny phaseCorrelate response (0.01), a genuine local action on static background keeps residual == 1.0.
    orig_pc = pm.cv2.phaseCorrelate
    monkeypatch.setattr(pm.cv2, 'phaseCorrelate', lambda a, b: (orig_pc(a, b)[0], 0.01))
    assert local_motion_residual(local_view, 10, 4, 24, 18) == 1.0
    monkeypatch.setattr(pm.cv2, 'phaseCorrelate', orig_pc)

    # Across many random seeds of static flat background + i.i.d. noise, bilinear variance shrinkage must never align.
    for seed in range(25):
        rg = np.random.default_rng(2000 + seed)
        noisy = []
        for i in range(5):
            im = np.clip(128.0 + rg.normal(0.0, 2.0, (112, 192, 3)), 0, 255).astype(np.uint8)
            im[30:78, 56 + i * 5:104 + i * 5] = obj
            noisy.append(im)
        nview = sequence([(i * 60, feature(im)) for i, im in enumerate(noisy)], 1.0)
        assert nview is not None
        assert local_motion_residual(nview, 10, 4, 24, 18) == 1.0


def test_corrupted_first_shift_recovered_by_robust_candidate_while_all_invalid_returns_none(monkeypatch):
    frames = _pan_with_irregular_block_edge(2)
    view = sequence([(i * 60, feature(im)) for i, im in enumerate(frames[1:6])], 1.0)
    assert view is not None
    orig_pc = pm.cv2.phaseCorrelate
    calls = {'n': 0}

    def corrupt_raw_only(a, b):
        calls['n'] += 1
        if calls['n'] % 2 == 1:
            return ((30.0, 0.0), 0.01)
        return orig_pc(a, b)

    monkeypatch.setattr(pm.cv2, 'phaseCorrelate', corrupt_raw_only)
    res = local_motion_residual(view, 10, 4, 24, 18)
    assert res is not None and res < 0.1

    # When every candidate lacks valid overlap, return None instead of fabricating 1.0.
    monkeypatch.setattr(pm.cv2, 'phaseCorrelate', lambda _a, _b: ((30.0, 0.0), 0.01))
    assert local_motion_residual(view, 10, 4, 24, 18) is None
