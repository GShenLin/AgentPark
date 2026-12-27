"""8Hz Semantic walkable-surface lane-keeping powered by CPU ONNX SegFormer-B0 ADE20K (~14.5ms/frame)."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import threading
from typing import Any

import numpy as np
from PIL import Image

from src.workspace_settings import get_workspace_root

_SEG_SIZE = 256
_NUM_BINS = 9
_IMAGENET_MEAN = np.array([0.485, 0.456, 0.406], dtype=np.float32).reshape(3, 1, 1)
_IMAGENET_STD = np.array([0.229, 0.224, 0.225], dtype=np.float32).reshape(3, 1, 1)

# ADE20K semantic class IDs (0-indexed, 150 classes):
_STAIRS_IDS = (53, 59, 96, 121)          # stairs, stairway, escalator, step
_PORTAL_IDS = (14,)                      # door / doorway
_FLOOR_IDS = (3, 6, 11, 13, 29, 52, 54)  # floor, road, sidewalk, earth, field, path, runway

_SESSION_LOCK = threading.Lock()
_CACHED_SESSION: Any = None
_SESSION_TRIED = False
_INPUT_NAME = ''


@dataclass(frozen=True)
class SemanticLaneGuidance:
    available: bool
    open_x: float
    center_walkable: float
    best_walkable: float
    stairs_ratio: float
    clearer_side: str
    blocked_ahead: bool
    bins: tuple[float, ...] = ()
    foot_walk_l: float = 0.0
    foot_walk_c: float = 0.0
    foot_walk_r: float = 0.0
    foot_curb_blocked: bool = False
    foot_open_side: str = 'd'

    def to_brief(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            'seg_mode': 'segformer_ade20k' if self.available else 'unavailable',
            'open_x': round(self.open_x, 3),
            'center_walk': round(self.center_walkable, 3),
            'best_walk': round(self.best_walkable, 3),
            'stairs_ratio': round(self.stairs_ratio, 3),
            'clearer_side': self.clearer_side,
            'blocked_ahead': self.blocked_ahead,
            'foot_walk_lcr': [round(self.foot_walk_l, 2), round(self.foot_walk_c, 2), round(self.foot_walk_r, 2)],
        }
        if self.foot_curb_blocked:
            out['foot_curb_blocked'] = True
            out['foot_open_side'] = 'left' if self.foot_open_side == 'a' else 'right'
        return out


def _default_segformer_path() -> Path:
    return Path(get_workspace_root()) / '.cache' / 'computer_use_models' / 'segformer-b0-finetuned-ade-512-512.onnx'


def _get_segformer_session(model_path: Path | None = None) -> tuple[Any | None, str]:
    global _CACHED_SESSION, _SESSION_TRIED, _INPUT_NAME
    if model_path is None and _SESSION_TRIED:
        return _CACHED_SESSION, _INPUT_NAME
    with _SESSION_LOCK:
        if model_path is None and _SESSION_TRIED:
            return _CACHED_SESSION, _INPUT_NAME
        path = model_path or _default_segformer_path()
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
            inp = sess.get_inputs()[0].name
            if model_path is None:
                _CACHED_SESSION = sess
                _INPUT_NAME = inp
                _SESSION_TRIED = True
            return sess, inp
        except Exception:
            if model_path is None:
                _SESSION_TRIED = True
            return None, ''


def segment_frame_classes(bgra: np.ndarray, *, model_path: Path | None = None) -> np.ndarray | None:
    """Run CPU SegFormer-B0 at 256x256 (~14.5ms) and return 2D ADE20K argmax class map."""
    sess, inp_name = _get_segformer_session(model_path)
    if sess is None or bgra.ndim != 3 or bgra.shape[2] < 3:
        return None
    rgb = bgra[:, :, 2::-1]
    img = Image.fromarray(rgb, mode='RGB').resize((_SEG_SIZE, _SEG_SIZE), Image.Resampling.BILINEAR)
    arr = np.asarray(img, dtype=np.float32) / 255.0
    tensor = ((arr.transpose(2, 0, 1) - _IMAGENET_MEAN) / _IMAGENET_STD)[None, ...]
    logits = sess.run(None, {inp_name: tensor})[0]
    return np.asarray(logits[0].argmax(axis=0), dtype=np.int16)


def analyze_class_map_lanes(
    cls_map: np.ndarray,
    *,
    target_x_hint: float | None = None,
) -> SemanticLaneGuidance:
    """Compute walkable-surface scores across 9 horizontal columns, prioritizing stairs/doors/floors over walls/clutter."""
    mh, mw = cls_map.shape[:2]
    y0, y1 = int(mh * 0.18), int(mh * 0.80)
    x0, x1 = int(mw * 0.06), int(mw * 0.94)
    band = cls_map[y0:y1, x0:x1]
    bh, bw = band.shape
    if band.size == 0 or bw < _NUM_BINS:
        return SemanticLaneGuidance(True, 0.5, 0.0, 0.0, 0.0, 'd', False, ())

    stairs_mask = np.isin(band, _STAIRS_IDS)
    portal_mask = np.isin(band, _PORTAL_IDS)
    floor_mask = np.isin(band, _FLOOR_IDS)
    score_map = (
        stairs_mask.astype(np.float32) * 1.55
        + portal_mask.astype(np.float32) * 1.25
        + floor_mask.astype(np.float32) * 1.00
    )
    # Ignore lower-center player avatar silhouette so third-person character body never biases steering.
    py0 = int(bh * 0.50)
    px0, px1 = int(bw * 0.36), int(bw * 0.64)
    valid_mask = np.ones((bh, bw), dtype=np.float32)
    valid_mask[py0:, px0:px1] = 0.0

    edges = np.linspace(0, bw, _NUM_BINS + 1, dtype=int)
    bins: list[float] = []
    centers: list[float] = []
    for i in range(_NUM_BINS):
        c0, c1 = int(edges[i]), max(int(edges[i]) + 1, int(edges[i + 1]))
        denom = float(valid_mask[:, c0:c1].sum())
        val = float((score_map[:, c0:c1] * valid_mask[:, c0:c1]).sum()) / max(1.0, denom)
        bins.append(round(val, 4))
        centers.append((x0 + 0.5 * (c0 + c1)) / float(mw))

    center_walk = float(np.mean(bins[3:6]))
    left_walk = float(np.mean(bins[0:4]))
    right_walk = float(np.mean(bins[5:9]))
    clearer_side = 'a' if left_walk >= right_walk else 'd'
    stairs_ratio = float(stairs_mask.mean())

    anchor = 0.5 if target_x_hint is None else max(0.15, min(0.85, float(target_x_hint)))
    window = 0.34 if target_x_hint is not None else 0.40
    candidates = [
        (bins[i] - 0.14 * abs(centers[i] - anchor), bins[i], centers[i])
        for i in range(_NUM_BINS)
        if abs(centers[i] - anchor) <= window
    ]
    if not candidates:
        candidates = [(bins[i], bins[i], centers[i]) for i in range(_NUM_BINS)]
    _, best_walk, best_x = max(candidates, key=lambda item: item[0])
    blocked = center_walk < 0.055 and best_walk < 0.08

    # Dedicated foot-contact band (y=65%..94%) detects knee-high stone curbs / stair sidewalls blocking the feet.
    fy0, fy1 = int(mh * 0.65), int(mh * 0.94)
    foot_band = cls_map[fy0:fy1, :]
    fw_mask = np.isin(foot_band, _STAIRS_IDS + _PORTAL_IDS + _FLOOR_IDS)
    c1, c2 = int(mw * 0.33), int(mw * 0.67)
    fl = float(fw_mask[:, :c1].mean()) if fw_mask.size else 0.0
    fc = float(fw_mask[:, c1:c2].mean()) if fw_mask.size else 0.0
    fr = float(fw_mask[:, c2:].mean()) if fw_mask.size else 0.0
    foot_open_side = 'a' if fl > fr else 'd'
    foot_curb_blocked = (fc < 0.055) and (max(fl, fr) >= 0.14) and ((max(fl, fr) - fc) >= 0.10)
    if foot_curb_blocked:
        clearer_side = foot_open_side

    return SemanticLaneGuidance(
        available=True,
        open_x=best_x,
        center_walkable=center_walk,
        best_walkable=best_walk,
        stairs_ratio=stairs_ratio,
        clearer_side=clearer_side,
        blocked_ahead=blocked,
        bins=tuple(bins),
        foot_walk_l=fl,
        foot_walk_c=fc,
        foot_walk_r=fr,
        foot_curb_blocked=foot_curb_blocked,
        foot_open_side=foot_open_side,
    )


def analyze_semantic_lane(
    bgra: np.ndarray,
    *,
    target_x_hint: float | None = None,
    use_onnx: bool = True,
) -> SemanticLaneGuidance:
    if use_onnx:
        cls_map = segment_frame_classes(bgra)
        if cls_map is not None:
            return analyze_class_map_lanes(cls_map, target_x_hint=target_x_hint)
    return SemanticLaneGuidance(False, 0.5, 0.0, 0.0, 0.0, 'd', False, ())


class SemanticLanePilot:
    """8Hz semantic walkable-surface pilot: centers on stairs/floors/doorways instead of chasing far flat walls."""

    def __init__(self, target_xy: tuple[float, float] | None = None, *, use_onnx: bool = True) -> None:
        self.target_x_hint = max(0.12, min(0.88, float(target_xy[0]))) if target_xy is not None else 0.5
        self._use_onnx = bool(use_onnx)
        self.frames = 0
        self.steer_count = 0
        self._cum_steer_dx = 0
        self.last_guidance: SemanticLaneGuidance | None = None

    def step(
        self,
        bgra: np.ndarray,
        *,
        counts_per_screen_x: float,
        counts_per_360: float = 2100.0,
        max_cum_deg: float = 22.0,
    ) -> int:
        g = analyze_semantic_lane(bgra, target_x_hint=self.target_x_hint, use_onnx=self._use_onnx)
        self.last_guidance = g
        self.frames += 1
        if not g.available:
            return 0
        # Only steer when an adjacent lane has meaningfully higher walkable/stairs score than dead-ahead.
        gain_walk = g.best_walkable - g.center_walkable
        if gain_walk < 0.075 or g.best_walkable < 0.08:
            return 0
        err_x = g.open_x - 0.5
        if abs(err_x) < 0.055:
            return 0
        raw = err_x * max(200.0, float(counts_per_screen_x)) * 0.40
        dx = int(round(max(-85.0, min(85.0, raw))))
        if abs(dx) < 10:
            return 0
        budget = int(round((max_cum_deg / 360.0) * max(800.0, float(counts_per_360))))
        clamped = max(-budget, min(budget, self._cum_steer_dx + dx))
        allowed = clamped - self._cum_steer_dx
        if abs(allowed) < 10:
            return 0
        self._cum_steer_dx = clamped
        self.steer_count += 1
        return allowed

    def summary(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            'frames': self.frames,
            'steer_count': self.steer_count,
            'cum_steer_dx': self._cum_steer_dx,
        }
        if self.last_guidance is not None:
            out.update(self.last_guidance.to_brief())
        return out
