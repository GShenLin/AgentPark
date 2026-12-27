"""Monocular 3D depth corridor analyzer (CPU ONNX Depth-Anything-V2-Small, ~42ms, zero GPU contention)."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import threading
from typing import Any

import numpy as np
from PIL import Image

from src.workspace_settings import get_workspace_root

_DEPTH_H = 168
_DEPTH_W = 224
_IMAGENET_MEAN = np.array([0.485, 0.456, 0.406], dtype=np.float32).reshape(3, 1, 1)
_IMAGENET_STD = np.array([0.229, 0.224, 0.225], dtype=np.float32).reshape(3, 1, 1)
_NUM_BINS = 9

_SESSION_LOCK = threading.Lock()
_CACHED_SESSION: Any = None
_SESSION_TRIED = False
_INPUT_NAME = ''


@dataclass(frozen=True)
class CorridorGuidance:
    available: bool
    open_x: float
    front_disparity: float
    best_disparity: float
    clearer_side: str
    blocked_ahead: bool
    bins: tuple[float, ...] = ()

    def to_brief(self) -> dict[str, Any]:
        return {
            'depth_mode': 'onnx' if self.available else 'fallback',
            'open_x': round(self.open_x, 3),
            'front_disp': round(self.front_disparity, 3),
            'best_disp': round(self.best_disparity, 3),
            'clearer_side': self.clearer_side,
            'blocked_ahead': self.blocked_ahead,
        }


def _default_depth_model_path() -> Path:
    return Path(get_workspace_root()) / '.cache' / 'computer_use_models' / 'depth-anything-v2-small.onnx'


def _get_depth_session(model_path: Path | None = None) -> tuple[Any | None, str]:
    global _CACHED_SESSION, _SESSION_TRIED, _INPUT_NAME
    if model_path is None and _SESSION_TRIED:
        return _CACHED_SESSION, _INPUT_NAME
    with _SESSION_LOCK:
        if model_path is None and _SESSION_TRIED:
            return _CACHED_SESSION, _INPUT_NAME
        path = model_path or _default_depth_model_path()
        if not path.is_file():
            if model_path is None:
                _SESSION_TRIED = True
            return None, ''
        try:
            import onnxruntime as ort

            opts = ort.SessionOptions()
            opts.intra_op_num_threads = 4
            opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
            sess = ort.InferenceSession(str(path), sess_options=opts, providers=['CPUExecutionProvider'])
            inp_name = sess.get_inputs()[0].name
            if model_path is None:
                _CACHED_SESSION = sess
                _INPUT_NAME = inp_name
                _SESSION_TRIED = True
            return sess, inp_name
        except Exception:
            if model_path is None:
                _SESSION_TRIED = True
            return None, ''


def estimate_disparity_map(bgra: np.ndarray, *, model_path: Path | None = None) -> np.ndarray | None:
    """Estimate relative inverse-depth (higher = closer obstacle, lower = deeper open space)."""
    sess, inp_name = _get_depth_session(model_path)
    if sess is None or bgra.ndim != 3 or bgra.shape[2] < 3:
        return None
    rgb = bgra[:, :, 2::-1]
    img = Image.fromarray(rgb, mode='RGB').resize((_DEPTH_W, _DEPTH_H), Image.Resampling.BILINEAR)
    arr = np.asarray(img, dtype=np.float32) / 255.0
    tensor = ((arr.transpose(2, 0, 1) - _IMAGENET_MEAN) / _IMAGENET_STD)[None, ...]
    out = sess.run(None, {inp_name: tensor})[0]
    disp = np.asarray(out[0], dtype=np.float32)
    return disp


def analyze_disparity_corridor(
    disparity: np.ndarray,
    *,
    target_x_hint: float | None = None,
) -> CorridorGuidance:
    """Compute navigable corridor bins, deepest opening near target_x_hint, and clearer lateral side."""
    dh, dw = disparity.shape[:2]
    y0, y1 = int(dh * 0.22), int(dh * 0.64)
    x0, x1 = int(dw * 0.08), int(dw * 0.92)
    band = disparity[y0:y1, x0:x1]
    bw = band.shape[1]
    if band.size == 0 or bw < _NUM_BINS:
        return CorridorGuidance(True, 0.5, 0.0, 0.0, 'd', False, ())

    edges = np.linspace(0, bw, _NUM_BINS + 1, dtype=int)
    bins: list[float] = []
    centers: list[float] = []
    for i in range(_NUM_BINS):
        c0, c1 = int(edges[i]), max(int(edges[i]) + 1, int(edges[i + 1]))
        bins.append(round(float(band[:, c0:c1].mean()), 4))
        cx = (x0 + 0.5 * (c0 + c1)) / float(dw)
        centers.append(cx)

    # Front center covers bins 3, 4, 5 (x ~ 0.36..0.64).
    front_disp = float(np.mean(bins[3:6]))
    left_disp = float(np.mean(bins[0:4]))
    right_disp = float(np.mean(bins[5:9]))
    clearer_side = 'a' if left_disp < right_disp else 'd'

    # Restrict steering search window around Coach's target_x_hint so we never wander into unintended rooms.
    anchor = 0.5 if target_x_hint is None else max(0.15, min(0.85, float(target_x_hint)))
    window = 0.34 if target_x_hint is not None else 0.42
    candidates = [
        (bins[i] + 0.12 * abs(centers[i] - anchor), bins[i], centers[i])
        for i in range(_NUM_BINS)
        if abs(centers[i] - anchor) <= window
    ]
    if not candidates:
        candidates = [(bins[i], bins[i], centers[i]) for i in range(_NUM_BINS)]
    _, best_disp, best_x = min(candidates, key=lambda item: item[0])

    # Blocked ahead when center disparity is high and substantially closer than the deepest nearby lane.
    blocked = (front_disp >= 1.85 and (front_disp - best_disp) >= 0.35) or front_disp >= 2.25
    return CorridorGuidance(
        available=True,
        open_x=best_x,
        front_disparity=front_disp,
        best_disparity=best_disp,
        clearer_side=clearer_side,
        blocked_ahead=blocked,
        bins=tuple(bins),
    )


def analyze_corridor(
    bgra: np.ndarray,
    *,
    target_x_hint: float | None = None,
    use_onnx: bool = True,
) -> CorridorGuidance:
    """Analyze 3D corridor openness using CPU Depth-Anything-V2 (falls back to fast 2D heuristic if unavailable)."""
    if use_onnx:
        disp = estimate_disparity_map(bgra)
        if disp is not None:
            return analyze_disparity_corridor(disp, target_x_hint=target_x_hint)

    # Lightweight fallback when ONNX model file is absent (e.g. minimal headless CI).
    fh, fw = bgra.shape[:2]
    sy, sx = max(1, fh // 54), max(1, fw // 96)
    small = bgra[::sy, ::sx, :3].astype(np.float32)
    gray = 0.114 * small[:, :, 0] + 0.587 * small[:, :, 1] + 0.299 * small[:, :, 2]
    h, w = gray.shape
    y0, y1 = int(h * 0.22), int(h * 0.70)
    mid = w // 2
    left = gray[y0:y1, int(w * 0.08) : max(1, mid - 2)]
    right = gray[y0:y1, min(w - 1, mid + 2) : int(w * 0.92)]

    def _openness(reg: np.ndarray) -> float:
        if reg.size < 4:
            return 0.0
        grad = float(np.abs(np.diff(reg, axis=1)).mean() + np.abs(np.diff(reg, axis=0)).mean())
        return float(reg.mean()) / 255.0 * 1.4 - (grad / 255.0) * 0.8

    clearer = 'a' if _openness(left) > _openness(right) else 'd'
    return CorridorGuidance(False, 0.5, 0.0, 0.0, clearer, False, ())
