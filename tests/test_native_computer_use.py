from __future__ import annotations

from types import SimpleNamespace

import cv2
import numpy as np
from PIL import Image

from src.computer_use.frame_diff import downscale_luma, mean_abs_diff
from src.computer_use.realtime.color_cues import color_mask
from src.computer_use.realtime.neural_tracker import MultiScaleCorrelationTracker
from src.native import computer_use as native_cu


def test_crop_resize_bgr_matches_opencv_nearest_and_area():
    rng = np.random.default_rng(7)
    bgra = rng.integers(0, 256, size=(720, 1280, 4), dtype=np.uint8)
    out = native_cu.crop_resize_bgr(bgra, crop_x=120, crop_y=60, crop_w=960, crop_h=540, dst_w=320, dst_h=180)
    expected = cv2.resize(bgra[60:600, 120:1080, :3], (320, 180), interpolation=cv2.INTER_AREA)
    assert out.shape == (180, 320, 3)
    assert int(np.max(np.abs(out.astype(np.int16) - expected.astype(np.int16)))) <= 1


def test_native_ncc_tracker_matches_and_suppresses_anchor():
    rng = np.random.default_rng(42)
    frame = rng.integers(20, 235, size=(360, 640, 3), dtype=np.uint8)
    patch = rng.integers(0, 255, size=(48, 48, 3), dtype=np.uint8)
    frame[100:148, 120:168] = patch
    frame[220:268, 410:458] = patch

    tracker = MultiScaleCorrelationTracker(score_threshold=0.5)
    tracker.init(frame, (120, 100, 48, 48))
    assert tracker.provider == "RustCPU"

    found, score, box, _ = tracker.update(frame)
    assert found and score > 0.99

    s_found, s_score, s_box, _ = tracker.update(frame, suppress_rect=(120, 100, 168, 148))
    assert s_found and s_score > 0.99
    assert s_box is not None
    assert abs(s_box[0] - 410) <= 1 and abs(s_box[1] - 220) <= 1


def test_probe_color_region_patterns_and_centroid():
    from src.computer_use.realtime.color_cues import color_fraction

    cases = [
        ("area", lambda im: im.__setitem__((slice(20, 40), slice(30, 70)), (0, 0, 255))),
        ("left_bar", lambda im: im.__setitem__((slice(20, 30), slice(0, 60)), (0, 0, 255))),
        ("horizontal", lambda im: im.__setitem__((50, slice(10, 90)), (0, 0, 255))),
        ("vertical", lambda im: im.__setitem__((slice(10, 80), 60), (0, 0, 255))),
    ]
    for pattern, paint in cases:
        img = np.zeros((100, 120, 3), dtype=np.uint8)
        paint(img)
        frac, centroid = native_cu.probe_color_region(
            img,
            x0=0,
            y0=0,
            x1=120,
            y1=100,
            hue=0,
            tolerance=12,
            min_saturation=120,
            max_saturation=255,
            min_value=120,
            max_value=255,
            pattern=pattern,
            radius=2,
            compute_centroid=(pattern == "area"),
        )
        hsv = cv2.cvtColor(img, cv2.COLOR_BGR2HSV)
        probe = SimpleNamespace(
            hue=0, tolerance=12, min_saturation=120, max_saturation=255,
            min_value=120, max_value=255, pattern=pattern,
        )
        expected = color_fraction(hsv, probe, color_mask(hsv, probe), 2)
        assert frac > 0.0
        assert abs(frac - expected) < 1e-4
        if pattern == "area":
            assert centroid is not None
            assert abs(centroid[0] - (50.0 / 120.0)) < 1e-4
            assert abs(centroid[1] - (30.0 / 100.0)) < 1e-4


def test_threat_flash_ratio_detects_red_and_gold_borders():
    img = np.zeros((100, 100, 3), dtype=np.uint8)
    img[:50, :] = (10, 10, 240)
    assert abs(native_cu.threat_flash_ratio(img, x0=0, y0=0, x1=100, y1=100) - 0.5) < 1e-4


def test_downscale_luma_and_mean_abs_diff():
    rng = np.random.default_rng(13)
    rgb = rng.integers(0, 256, size=(360, 640, 3), dtype=np.uint8)
    luma_pil_img = downscale_luma(Image.fromarray(rgb))
    luma_arr = native_cu.downscale_luma_array(rgb, is_bgr=False, dst_w=160, dst_h=90)
    assert len(luma_pil_img) == 160 * 90
    assert len(luma_arr) == 160 * 90
    assert mean_abs_diff(luma_pil_img, luma_arr) == 0.0


def test_crop_resize_diff_ratio():
    frame1 = np.full((120, 160, 3), 50, dtype=np.uint8)
    frame2 = frame1.copy()
    frame2[:, :80] = 200
    s1, r1 = native_cu.crop_resize_diff_ratio(
        None, frame1, crop_x=0, crop_y=0, crop_w=160, crop_h=120, dst_w=32, dst_h=24, threshold=20
    )
    assert r1 == 0.0
    s2, r2 = native_cu.crop_resize_diff_ratio(
        s1, frame2, crop_x=0, crop_y=0, crop_w=160, crop_h=120, dst_w=32, dst_h=24, threshold=20
    )
    assert len(s2) == 32 * 24 * 3
    assert abs(r2 - 0.5) < 0.05
