"""Adaptive frame-diff settling, image encoding profiles, coordinate scaling, and 1:1 ROI crops."""
from __future__ import annotations

import base64
import io
import time
from typing import Callable

from src.runtime_cancellation import raise_if_cancel_requested, sleep_with_cancel
from .contracts import ComputerUseError, integer

IMAGE_PROFILES = {
    'fast': {'max_edge': 1280, 'format': 'JPEG', 'mime_type': 'image/jpeg', 'quality': 80},
    'balanced': {'max_edge': 1600, 'format': 'JPEG', 'mime_type': 'image/jpeg', 'quality': 88},
    'crisp': {'max_edge': None, 'format': 'PNG', 'mime_type': 'image/png', 'compress_level': 1},
}

SETTLE_MODES = ('smart', 'fixed', 'none')
_THUMB_SIZE = (160, 90)
MAX_ROI_EDGE = 640


def downscale_luma(image) -> bytes:
    """Produce a tiny grayscale fingerprint for fast frame-diff comparison."""
    import numpy as np
    from src.native import computer_use as native_cu

    if isinstance(image, np.ndarray):
        return native_cu.downscale_luma_array(image, is_bgr=True, dst_w=_THUMB_SIZE[0], dst_h=_THUMB_SIZE[1])
    mode = getattr(image, 'mode', None)
    if mode in ('RGB', 'RGBA', 'L'):
        arr = np.asarray(image, dtype=np.uint8)
        return native_cu.downscale_luma_array(arr, is_bgr=False, dst_w=_THUMB_SIZE[0], dst_h=_THUMB_SIZE[1])
    arr = np.asarray(image.convert('RGB'), dtype=np.uint8)
    return native_cu.downscale_luma_array(arr, is_bgr=False, dst_w=_THUMB_SIZE[0], dst_h=_THUMB_SIZE[1])


def mean_abs_diff(first: bytes, second: bytes) -> float:
    """Average absolute luma difference (0..255) between two equal-sized thumbnails."""
    if len(first) != len(second) or not first:
        return 255.0
    from src.native import computer_use as native_cu
    return native_cu.mean_abs_diff_u8(first, second)


def smart_settle_capture(
    capture_fn: Callable[[], object],
    cancel,
    *,
    pre_thumbnail: bytes | None,
    max_settle_ms: int,
    poll_ms: int = 25,
    change_threshold: float = 0.25,
    stable_threshold: float = 0.12,
    clock: Callable[[], float] = time.perf_counter,
) -> tuple[object, str, int]:
    """Poll captures until the UI reacts and stabilizes, or until max_settle_ms expires."""
    raise_if_cancel_requested(cancel)
    started = clock()
    image = capture_fn()
    if max_settle_ms <= 0:
        return image, 'immediate', 0

    deadline = started + max_settle_ms / 1000.0
    react_deadline = started + min(110, max_settle_ms) / 1000.0
    prev_thumb = downscale_luma(image)
    reacted = pre_thumbnail is None or mean_abs_diff(pre_thumbnail, prev_thumb) >= change_threshold
    stable_count = 0

    while True:
        now = clock()
        if now >= deadline:
            return image, 'timeout', round((now - started) * 1000)
        wait_sec = min(poll_ms / 1000.0, deadline - now)
        if wait_sec > 0:
            sleep_with_cancel(wait_sec, cancel)
        raise_if_cancel_requested(cancel)
        image = capture_fn()
        thumb = downscale_luma(image)
        if not reacted:
            if pre_thumbnail is None or mean_abs_diff(pre_thumbnail, thumb) >= change_threshold:
                reacted = True
                stable_count = 0
            elif clock() >= react_deadline:
                # No visual reaction within the initial reaction window; return immediately.
                return image, 'no_change', round((clock() - started) * 1000)
        else:
            if mean_abs_diff(prev_thumb, thumb) <= stable_threshold:
                stable_count += 1
                if stable_count >= 2:
                    return image, 'frame_stable', round((clock() - started) * 1000)
            else:
                stable_count = 0
        prev_thumb = thumb


def prepare_display_image(image, profile: str):
    """Resize according to profile without distorting aspect ratio; returns (image, mime_type)."""
    spec = IMAGE_PROFILES.get(profile)
    if spec is None:
        raise ComputerUseError(f'image_profile must be one of {sorted(IMAGE_PROFILES)}')
    max_edge = spec['max_edge']
    prepared = image.convert('RGB')
    if max_edge is not None and (prepared.width > max_edge or prepared.height > max_edge):
        from PIL import Image
        prepared = prepared.copy()
        resampling = Image.Resampling.BILINEAR if profile == 'fast' else Image.Resampling.LANCZOS
        prepared.thumbnail((max_edge, max_edge), resampling)
    return prepared, spec['mime_type']


def encode_prepared_image(image, profile: str) -> tuple[str, str]:
    """Encode an already-sized RGB image to base64 according to its profile."""
    spec = IMAGE_PROFILES.get(profile)
    if spec is None:
        raise ComputerUseError(f'image_profile must be one of {sorted(IMAGE_PROFILES)}')
    stream = io.BytesIO()
    if spec['format'] == 'JPEG':
        image.convert('RGB').save(stream, format='JPEG', quality=spec['quality'])
    else:
        image.save(stream, format='PNG', compress_level=spec['compress_level'])
    return spec['mime_type'], base64.b64encode(stream.getvalue()).decode('ascii')


def scale_coordinate(value: int, *, image_extent: int, window_extent: int, name: str) -> int:
    """Map an integer coordinate in returned image pixels back to native window pixels."""
    coord = integer(value, name, 0, max(0, image_extent - 1))
    if image_extent <= 0 or window_extent <= 0:
        raise ComputerUseError(f'Invalid coordinate bounds for {name}.')
    if image_extent == window_extent:
        return coord
    mapped = round((coord + 0.5) * window_extent / image_extent - 0.5)
    return max(0, min(window_extent - 1, mapped))


def render_roi_crop(
    image,
    *,
    x: int,
    y: int,
    width: int,
    height: int,
    grid_step: int = 20,
) -> tuple[str, dict]:
    """Crop a 1:1 native-pixel region and overlay a window-pixel coordinate grid."""
    from PIL import ImageDraw, ImageFont

    x = integer(x, 'x', 0, max(0, image.width - 1))
    y = integer(y, 'y', 0, max(0, image.height - 1))
    width = integer(width, 'width', 16, MAX_ROI_EDGE)
    height = integer(height, 'height', 16, MAX_ROI_EDGE)
    grid_step = integer(grid_step, 'grid_step', 10, 100)

    right = min(image.width, x + width)
    bottom = min(image.height, y + height)
    if right - x < 16 or bottom - y < 16:
        raise ComputerUseError('Requested ROI region is too small inside the window bounds.')

    crop = image.crop((x, y, right, bottom)).convert('RGB')
    draw = ImageDraw.Draw(crop)
    font = ImageFont.load_default()
    cw, ch = crop.size

    for gx in range(grid_step, cw, grid_step):
        draw.line((gx, 0, gx, ch - 1), fill='#00e5ff', width=1)
        label = str(x + gx)
        draw.rectangle((gx + 1, 1, gx + 1 + len(label) * 6 + 2, 12), fill='black')
        draw.text((gx + 2, 2), label, font=font, fill='#00e5ff')
    for gy in range(grid_step, ch, grid_step):
        draw.line((0, gy, cw - 1, gy), fill='#00e5ff', width=1)
        label = str(y + gy)
        draw.rectangle((1, gy + 1, 1 + len(label) * 6 + 2, gy + 12), fill='black')
        draw.text((2, gy + 2), label, font=font, fill='#00e5ff')

    stream = io.BytesIO()
    crop.save(stream, format='PNG', compress_level=1)
    b64 = base64.b64encode(stream.getvalue()).decode('ascii')
    meta = {
        'origin_x': x,
        'origin_y': y,
        'width': cw,
        'height': ch,
        'grid_step': grid_step,
        'coordinate_space': 'window_pixels',
        'mime_type': 'image/png',
        'meaning': (
            f'1:1 native-pixel ROI crop of window region ({x},{y})..({right},{bottom}). '
            'Grid labels show exact window-pixel coordinates; use these coordinates directly '
            'with coordinate_space="window_pixels" or convert to image space.'
        ),
    }
    return b64, meta
