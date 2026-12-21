"""Typed Python facade over the compiled Rust Computer Use native extension."""
from __future__ import annotations

import numpy as np

from src.native import _agentpark_native as _native

NativeNccTracker = _native.NativeNccTracker


def _as_contiguous_u8(image: np.ndarray) -> np.ndarray:
    arr = np.asarray(image, dtype=np.uint8)
    return arr if arr.flags.c_contiguous else np.ascontiguousarray(arr)


def crop_resize_bgr(
    image: np.ndarray,
    *,
    crop_x: int,
    crop_y: int,
    crop_w: int,
    crop_h: int,
    dst_w: int,
    dst_h: int,
) -> np.ndarray:
    arr = _as_contiguous_u8(image)
    h, w, ch = arr.shape
    raw = _native.crop_resize_bgr(arr, w, h, ch, crop_x, crop_y, crop_w, crop_h, dst_w, dst_h)
    return np.frombuffer(raw, dtype=np.uint8).reshape((dst_h, dst_w, 3)).copy()


def downscale_luma_array(
    image: np.ndarray,
    *,
    is_bgr: bool,
    dst_w: int = 160,
    dst_h: int = 90,
) -> bytes:
    arr = _as_contiguous_u8(image)
    if arr.ndim == 2:
        h, w = arr.shape
        ch = 1
    else:
        h, w, ch = arr.shape
    return _native.downscale_luma(arr, w, h, ch, is_bgr, dst_w, dst_h)


def mean_abs_diff_u8(first: bytes, second: bytes) -> float:
    return float(_native.mean_abs_diff_u8(first, second))


def crop_resize_diff_ratio(
    prev_small: bytes | None,
    image: np.ndarray,
    *,
    crop_x: int,
    crop_y: int,
    crop_w: int,
    crop_h: int,
    dst_w: int,
    dst_h: int,
    threshold: int,
) -> tuple[bytes, float]:
    arr = _as_contiguous_u8(image)
    h, w, ch = arr.shape
    sample, ratio = _native.crop_resize_diff_ratio(
        prev_small, arr, w, h, ch, crop_x, crop_y, crop_w, crop_h, dst_w, dst_h, threshold
    )
    return bytes(sample), float(ratio)


def probe_color_region(
    bgr: np.ndarray,
    *,
    x0: int,
    y0: int,
    x1: int,
    y1: int,
    hue: int,
    tolerance: int,
    min_saturation: int,
    max_saturation: int,
    min_value: int,
    max_value: int,
    pattern: str,
    radius: int,
    compute_centroid: bool = False,
) -> tuple[float, tuple[float, float] | None]:
    arr = _as_contiguous_u8(bgr)
    h, w, ch = arr.shape
    return _native.probe_color_region(
        arr, w, h, ch, x0, y0, x1, y1,
        hue, tolerance, min_saturation, max_saturation, min_value, max_value,
        pattern, radius, compute_centroid,
    )


def threat_flash_ratio(
    bgr: np.ndarray,
    *,
    x0: int,
    y0: int,
    x1: int,
    y1: int,
) -> float:
    arr = _as_contiguous_u8(bgr)
    h, w, ch = arr.shape
    return float(_native.threat_flash_ratio(arr, w, h, ch, x0, y0, x1, y1))


send_key_event = getattr(_native, "send_key_event", None)
send_mouse_event = getattr(_native, "send_mouse_event", None)
send_move_relative = getattr(_native, "send_move_relative", None)
send_move_cursor = getattr(_native, "send_move_cursor", None)
