"""GPU-accelerated ViTTrack ONNX 2D target tracker, Kalman predictor, and 2D correlation fallback."""
from __future__ import annotations

from dataclasses import dataclass
import math
from pathlib import Path
import threading
from time import perf_counter

import cv2
import numpy as np

from ..contracts import ComputerUseError
from .model_assets import (
    VITTRACK_SPEC,
    ensure_model_asset,
    has_verified_model,
    onnxruntime_available,
    select_onnx_providers,
)

class UntrackableTarget(ComputerUseError):
    """A proposed visual patch cannot be initialized, before any policy publication."""


_MEAN = np.array([0.485, 0.456, 0.406], dtype=np.float32)
_STD = np.array([0.229, 0.224, 0.225], dtype=np.float32)
_HANNING_1D = np.hanning(18)[1:-1].astype(np.float32)
_HANNING_2D = np.outer(_HANNING_1D, _HANNING_1D)
_TRACK_SCALES = (0.82, 1.0, 1.22)

_SESSION_LOCK = threading.Lock()
_SESSION_CACHE: dict[tuple[str, tuple[str, ...]], tuple[object, str]] = {}


@dataclass(frozen=True)
class TrackObservation:
    """Normalized 2D target tracking state produced by System-1 local vision."""

    found: bool
    coasting: bool
    score: float
    offset_x: float | None
    offset_y: float | None
    box_norm: tuple[float, float, float, float] | None  # (x, y, w, h) in [0, 1]
    velocity: tuple[float, float]  # (vx, vy) in half-viewport units / sec
    scale_ratio: float  # current_area_sqrt / initial_area_sqrt
    backend: str
    provider: str
    latency_ms: float


class Kalman2D:
    """Lightweight 6-state constant-velocity Kalman filter [cx, cy, vx, vy, w, h] in normalized coords."""

    def __init__(self, *, process_noise: float = 0.12, measure_noise: float = 0.0012):
        self.q_base = process_noise
        self.r_base = measure_noise
        self.state: np.ndarray | None = None
        self.cov: np.ndarray | None = None
        self.last_time: float | None = None
        self.last_measure_time: float | None = None
        self.init_size: float = 1.0

    def reset(self, cx: float, cy: float, w: float, h: float, now: float) -> None:
        self.state = np.array([cx, cy, 0.0, 0.0, max(1e-3, w), max(1e-3, h)], dtype=np.float64)
        self.cov = np.diag([0.05, 0.05, 0.5, 0.5, 0.05, 0.05]).astype(np.float64)
        self.last_time = now
        self.last_measure_time = now
        self.init_size = max(1e-3, math.sqrt(max(1e-6, w * h)))

    def predict(self, now: float) -> tuple[float, float, float, float, float, float] | None:
        if self.state is None or self.cov is None or self.last_time is None:
            return None
        dt = max(0.0, min(0.25, now - self.last_time))
        self.last_time = now
        if dt > 0.0:
            F = np.eye(6, dtype=np.float64)
            F[0, 2] = dt
            F[1, 3] = dt
            # Mild velocity damping during occlusion so coasting never runs off indefinitely.
            damp = math.exp(-dt * 2.2)
            F[2, 2] = damp
            F[3, 3] = damp
            Q = np.diag([
                self.q_base * dt * dt,
                self.q_base * dt * dt,
                self.q_base * dt * 4.0,
                self.q_base * dt * 4.0,
                self.q_base * dt * 0.25,
                self.q_base * dt * 0.25,
            ])
            self.state = F @ self.state
            self.cov = F @ self.cov @ F.T + Q
            self.state[0] = float(np.clip(self.state[0], -0.25, 1.25))
            self.state[1] = float(np.clip(self.state[1], -0.25, 1.25))
            self.state[4] = float(np.clip(self.state[4], 0.015, 0.95))
            self.state[5] = float(np.clip(self.state[5], 0.015, 0.95))
        cx, cy, vx, vy, w, h = (float(v) for v in self.state)
        return cx, cy, vx, vy, w, h

    def update(self, cx: float, cy: float, w: float, h: float, now: float) -> tuple[float, float, float, float, float, float]:
        if self.state is None:
            self.reset(cx, cy, w, h, now)
        else:
            self.predict(now)
            H = np.zeros((4, 6), dtype=np.float64)
            H[0, 0] = 1.0
            H[1, 1] = 1.0
            H[2, 4] = 1.0
            H[3, 5] = 1.0
            R = np.diag([self.r_base, self.r_base, self.r_base * 2.0, self.r_base * 2.0])
            z = np.array([cx, cy, max(1e-3, w), max(1e-3, h)], dtype=np.float64)
            y = z - H @ self.state
            S = H @ self.cov @ H.T + R
            K = self.cov @ H.T @ np.linalg.inv(S)
            self.state = self.state + K @ y
            self.cov = (np.eye(6) - K @ H) @ self.cov
            self.last_measure_time = now
        cx_f, cy_f, vx_f, vy_f, w_f, h_f = (float(v) for v in self.state)
        return cx_f, cy_f, vx_f, vy_f, w_f, h_f

    @property
    def scale_ratio(self) -> float:
        if self.state is None:
            return 1.0
        cur = math.sqrt(max(1e-6, float(self.state[4]) * float(self.state[5])))
        return round(cur / self.init_size, 3)


def _crop_vittrack(bgr: np.ndarray, box: tuple[float, float, float, float], factor: float, out_size: int) -> tuple[np.ndarray, int]:
    x, y, w, h = box
    crop_sz = max(16, math.ceil(math.sqrt(max(1.0, w * h)) * factor))
    cx = x + 0.5 * w
    cy = y + 0.5 * h
    x1 = round(cx - crop_sz * 0.5)
    y1 = round(cy - crop_sz * 0.5)
    x2 = x1 + crop_sz
    y2 = y1 + crop_sz
    img_h, img_w = bgr.shape[:2]
    x1_pad = max(0, -x1)
    y1_pad = max(0, -y1)
    x2_pad = max(0, x2 - img_w)
    y2_pad = max(0, y2 - img_h)
    roi = bgr[max(0, y1):min(img_h, y2), max(0, x1):min(img_w, x2)]
    if roi.size == 0:
        roi = np.zeros((crop_sz, crop_sz, 3), dtype=np.uint8)
    elif x1_pad or y1_pad or x2_pad or y2_pad:
        roi = cv2.copyMakeBorder(roi, y1_pad, y2_pad, x1_pad, x2_pad, cv2.BORDER_CONSTANT, value=(0, 0, 0))
    resized = cv2.resize(roi, (out_size, out_size), interpolation=cv2.INTER_LINEAR)
    rgb = cv2.cvtColor(resized, cv2.COLOR_BGR2RGB).astype(np.float32) * (1.0 / 255.0)
    norm = (rgb - _MEAN) / _STD
    blob = np.ascontiguousarray(np.transpose(norm, (2, 0, 1))[None, ...], dtype=np.float32)
    return blob, crop_sz


def _get_vittrack_session(model_path: Path, *, prefer_gpu: bool = True) -> tuple[object, str]:
    import onnxruntime as ort

    providers = tuple(select_onnx_providers(prefer_gpu=prefer_gpu))
    key = (str(model_path), providers)
    with _SESSION_LOCK:
        cached = _SESSION_CACHE.get(key)
        if cached is not None:
            return cached
        opts = ort.SessionOptions()
        opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        opts.intra_op_num_threads = 2
        session = ort.InferenceSession(str(model_path), sess_options=opts, providers=list(providers))
        active = session.get_providers()
        primary = active[0] if active else 'CPUExecutionProvider'
        _SESSION_CACHE[key] = (session, primary)
        return session, primary


def warm_cached_tracker(backend: str) -> None:
    """Load a verified local session before taking a time-sensitive route sample."""
    if backend in ('auto', 'vittrack') and onnxruntime_available() and has_verified_model():
        _get_vittrack_session(ensure_model_asset(download=False))


class VitTrackOnnxEngine:
    """Vision Transformer tracker running on ONNX Runtime (DirectML / CUDA / CPU)."""

    backend_name = 'vittrack_onnx'

    def __init__(self, model_path: Path, *, prefer_gpu: bool = True, score_threshold: float = 0.36):
        self.session, self.provider = _get_vittrack_session(model_path, prefer_gpu=prefer_gpu)
        self.score_threshold = score_threshold
        inputs = self.session.get_inputs()
        self._t_name = inputs[0].name
        self._s_name = inputs[1].name
        self._template: np.ndarray | None = None
        self._box: tuple[float, float, float, float] | None = None

    def init(self, bgr: np.ndarray, box: tuple[float, float, float, float]) -> None:
        self._template, _ = _crop_vittrack(bgr, box, factor=2.0, out_size=128)
        self._box = tuple(float(v) for v in box)

    def _run_search(self, bgr: np.ndarray, center_box: tuple[float, float, float, float], factor: float) -> tuple[float, tuple[float, float, float, float], float]:
        assert self._template is not None
        started = perf_counter()
        search_blob, crop_sz = _crop_vittrack(bgr, center_box, factor=factor, out_size=256)
        conf, size_map, offset_map = self.session.run(
            None, {self._t_name: self._template, self._s_name: search_blob}
        )
        latency_ms = (perf_counter() - started) * 1000.0
        raw_conf = conf[0, 0]
        weighted = raw_conf * _HANNING_2D
        py, px = divmod(int(np.argmax(weighted)), 16)
        score = float(raw_conf[py, px])
        cx_n = (px + float(offset_map[0, 0, py, px])) / 16.0
        cy_n = (py + float(offset_map[0, 1, py, px])) / 16.0
        w_n = float(np.clip(size_map[0, 0, py, px], 0.03, 0.95))
        h_n = float(np.clip(size_map[0, 1, py, px], 0.03, 0.95))
        prev_cx = center_box[0] + 0.5 * center_box[2]
        prev_cy = center_box[1] + 0.5 * center_box[3]
        img_h, img_w = bgr.shape[:2]
        new_w = float(np.clip(w_n * crop_sz, 10.0, img_w * 0.92))
        new_h = float(np.clip(h_n * crop_sz, 10.0, img_h * 0.92))
        new_cx = float(np.clip(prev_cx + (cx_n - 0.5) * crop_sz, 0.0, img_w - 1.0))
        new_cy = float(np.clip(prev_cy + (cy_n - 0.5) * crop_sz, 0.0, img_h - 1.0))
        box = (
            float(np.clip(new_cx - 0.5 * new_w, 0.0, max(0.0, img_w - new_w))),
            float(np.clip(new_cy - 0.5 * new_h, 0.0, max(0.0, img_h - new_h))),
            new_w,
            new_h,
        )
        return score, box, latency_ms

    def update(self, bgr: np.ndarray, *, predicted_box: tuple[float, float, float, float] | None = None, wide: bool = False) -> tuple[bool, float, tuple[float, float, float, float], float]:
        if self._template is None or self._box is None:
            return False, 0.0, (0.0, 0.0, 0.0, 0.0), 0.0
        anchor_box = predicted_box if predicted_box is not None else self._box
        score, box, latency_ms = self._run_search(bgr, anchor_box, factor=6.0 if wide else 4.0)
        if score >= self.score_threshold:
            self._box = box
            return True, score, box, latency_ms
        return False, score, box, latency_ms


class MultiScaleCorrelationTracker:
    """Upgraded 2D multi-scale normalized cross-correlation tracker (Rust FFT+Rayon accelerated)."""

    backend_name = 'correlation_2d'
    provider = 'RustCPU'

    def __init__(self, *, score_threshold: float = 0.55):
        self.score_threshold = score_threshold
        self._patches: tuple[tuple[np.ndarray, float], ...] = ()
        self._base_size: tuple[float, float] = (16.0, 16.0)
        self._native = None

    def init(self, bgr: np.ndarray, box: tuple[float, float, float, float]) -> None:
        from src.native import computer_use as native_cu

        gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
        gh, gw = gray.shape
        x, y, w, h = (round(v) for v in box)
        x0, y0 = max(0, x), max(0, y)
        x1, y1 = min(gw, x + max(8, w)), min(gh, y + max(8, h))
        patch = gray[y0:y1, x0:x1].copy()
        if patch.size == 0 or patch.std() < 8.0:
            raise UntrackableTarget('Target lacks visual contrast. Choose a distinctive feature.')
        self._base_size = (float(x1 - x0), float(y1 - y0))
        patches: list[tuple[np.ndarray, float]] = []
        ph, pw = patch.shape
        for scale in _TRACK_SCALES:
            if scale == 1.0:
                patches.append((np.ascontiguousarray(patch, dtype=np.uint8), 1.0))
                continue
            nh, nw = round(ph * scale), round(pw * scale)
            if nh < 8 or nw < 8 or nh > gh or nw > gw:
                continue
            interp = cv2.INTER_AREA if scale < 1.0 else cv2.INTER_LINEAR
            resized = np.ascontiguousarray(cv2.resize(patch, (nw, nh), interpolation=interp), dtype=np.uint8)
            patches.append((resized, scale))
        self._patches = tuple(patches)
        tracker = native_cu.NativeNccTracker(float(self.score_threshold))
        tracker.set_templates(gh, gw, [(p, p.shape[0], p.shape[1]) for p, _ in self._patches])
        self._native = tracker

    def update(
        self,
        bgr: np.ndarray,
        *,
        suppress_rect: tuple[int, int, int, int] | None = None,
    ) -> tuple[bool, float, tuple[float, float, float, float], float]:
        if not self._patches or self._native is None:
            return False, 0.0, (0.0, 0.0, 0.0, 0.0), 0.0
        arr = np.asarray(bgr, dtype=np.uint8)
        if not arr.flags.c_contiguous:
            arr = np.ascontiguousarray(arr)
        if arr.ndim == 2:
            gh, gw = arr.shape
            ch = 1
        else:
            gh, gw, ch = arr.shape
        found, score, mx, my, pw, ph, latency_ms = self._native.update(arr, gh, gw, ch, suppress_rect)
        return bool(found), float(score), (float(mx), float(my), float(pw), float(ph)), float(latency_ms)


class VisualTargetTracker:
    """Unified System-1 target tracker combining ViTTrack ONNX (GPU) or 2D NCC with Kalman coasting."""

    def __init__(
        self,
        *,
        backend: str = 'auto',
        coast_ms: int = 400,
        correlation_threshold: float = 0.55,
        vittrack_threshold: float = 0.36,
        model_dir: Path | None = None,
        allow_download: bool = False,
        clock=perf_counter,
    ):
        self.requested_backend = backend
        self.coast_sec = max(0.0, coast_ms / 1000.0)
        self.correlation_threshold = correlation_threshold
        self.vittrack_threshold = vittrack_threshold
        self.model_dir = model_dir
        self.allow_download = allow_download
        self.clock = clock
        self.kalman = Kalman2D()
        self._engine: VitTrackOnnxEngine | MultiScaleCorrelationTracker | None = None
        self._reseed_ncc: MultiScaleCorrelationTracker | None = None
        self._updates = 0
        self._misses = 0
        self._active_backend = 'none'
        self._active_provider = 'none'

    @property
    def active_backend(self) -> str:
        return self._active_backend

    @property
    def active_provider(self) -> str:
        return self._active_provider

    def _can_use_vittrack(self, bgr: np.ndarray, box: tuple[float, float, float, float]) -> bool:
        if not onnxruntime_available():
            return False
        if not has_verified_model(VITTRACK_SPEC, model_dir=self.model_dir) and not self.allow_download:
            return False
        h, w = bgr.shape[:2]
        # Tiny synthetic frames/patches lack semantic ViT structure; keep correlation for <160px test frames.
        return w >= 160 and h >= 120 and box[2] >= 16 and box[3] >= 16

    def init(self, bgr: np.ndarray, box: tuple[float, float, float, float]) -> None:
        img_h, img_w = bgr.shape[:2]
        use_vit = False
        if self.requested_backend == 'vittrack':
            if not onnxruntime_available():
                raise ComputerUseError('tracker.backend="vittrack" requires onnxruntime-directml or onnxruntime-gpu.')
            model_path = ensure_model_asset(VITTRACK_SPEC, model_dir=self.model_dir, download=self.allow_download)
            engine: VitTrackOnnxEngine | MultiScaleCorrelationTracker = VitTrackOnnxEngine(
                model_path, prefer_gpu=True, score_threshold=self.vittrack_threshold
            )
            use_vit = True
        elif self.requested_backend == 'auto' and self._can_use_vittrack(bgr, box):
            model_path = ensure_model_asset(VITTRACK_SPEC, model_dir=self.model_dir, download=self.allow_download)
            engine = VitTrackOnnxEngine(model_path, prefer_gpu=True, score_threshold=self.vittrack_threshold)
            use_vit = True
        else:
            engine = MultiScaleCorrelationTracker(score_threshold=self.correlation_threshold)

        # Always check target contrast even for neural mode so blank sky/black crops fail early.
        x, y, bw, bh = (round(v) for v in box)
        crop = bgr[max(0, y):min(img_h, y + max(8, bh)), max(0, x):min(img_w, x + max(8, bw))]
        if crop.size == 0 or cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY).std() < 8.0:
            raise UntrackableTarget('Target lacks visual contrast. Choose a distinctive feature.')

        engine.init(bgr, box)
        self._engine = engine
        self._reseed_ncc = None
        if use_vit:
            try:
                reseed = MultiScaleCorrelationTracker(score_threshold=0.52)
                reseed.init(bgr, box)
                self._reseed_ncc = reseed
            except ComputerUseError:
                self._reseed_ncc = None
        self._updates = 0
        self._active_backend = engine.backend_name if use_vit else 'correlation_2d'
        self._active_provider = engine.provider
        self._misses = 0
        now = self.clock()
        self.kalman.reset(
            (box[0] + 0.5 * box[2]) / img_w,
            (box[1] + 0.5 * box[3]) / img_h,
            box[2] / img_w,
            box[3] / img_h,
            now,
        )

    def clear(self) -> None:
        self._engine = None
        self._misses = 0
        self.kalman.state = None

    def update(
        self,
        bgr: np.ndarray,
        *,
        suppress_rect: tuple[int, int, int, int] | None = None,
    ) -> TrackObservation:
        if self._engine is None:
            return TrackObservation(
                found=False, coasting=False, score=0.0, offset_x=None, offset_y=None,
                box_norm=None, velocity=(0.0, 0.0), scale_ratio=1.0,
                backend=self._active_backend, provider=self._active_provider, latency_ms=0.0,
            )
        now = self.clock()
        img_h, img_w = bgr.shape[:2]
        pred = self.kalman.predict(now)
        pred_px = None
        if pred is not None:
            pcx, pcy, _, _, pw, ph = pred
            pred_px = (
                (pcx - 0.5 * pw) * img_w,
                (pcy - 0.5 * ph) * img_h,
                pw * img_w,
                ph * img_h,
            )

        self._updates += 1
        if isinstance(self._engine, VitTrackOnnxEngine):
            wide = self._updates <= 3 or self._misses >= 1
            found, score, box, latency_ms = self._engine.update(bgr, predicted_box=pred_px, wide=wide)
            if not found and self._reseed_ncc is not None:
                ncc_found, ncc_score, ncc_box, ncc_ms = self._reseed_ncc.update(bgr, suppress_rect=suppress_rect)
                latency_ms += ncc_ms
                if ncc_found:
                    found, score, box = True, ncc_score, ncc_box
                    self._engine._box = box
            if found and suppress_rect is not None:
                cx = box[0] + 0.5 * box[2]
                cy = box[1] + 0.5 * box[3]
                if suppress_rect[0] <= cx < suppress_rect[2] and suppress_rect[1] <= cy < suppress_rect[3]:
                    found = False
        else:
            found, score, box, latency_ms = self._engine.update(bgr, suppress_rect=suppress_rect)

        if found:
            self._misses = 0
            bx, by, bw, bh = box
            cx_n = (bx + 0.5 * bw) / img_w
            cy_n = (by + 0.5 * bh) / img_h
            w_n = bw / img_w
            h_n = bh / img_h
            fx, fy, vx, vy, fw, fh = self.kalman.update(cx_n, cy_n, w_n, h_n, now)
            return TrackObservation(
                found=True,
                coasting=False,
                score=round(score, 4),
                offset_x=fx * 2.0 - 1.0,
                offset_y=fy * 2.0 - 1.0,
                box_norm=(
                    round(max(0.0, fx - 0.5 * fw), 4),
                    round(max(0.0, fy - 0.5 * fh), 4),
                    round(fw, 4),
                    round(fh, 4),
                ),
                velocity=(round(vx * 2.0, 3), round(vy * 2.0, 3)),
                scale_ratio=self.kalman.scale_ratio,
                backend=self._active_backend,
                provider=self._active_provider,
                latency_ms=round(latency_ms, 2),
            )

        self._misses += 1
        # Smooth Kalman coasting across brief hit-stop/occlusions/dodge animations.
        if (
            self.coast_sec > 0.0
            and pred is not None
            and self.kalman.last_measure_time is not None
            and (now - self.kalman.last_measure_time) <= self.coast_sec
        ):
            pcx, pcy, vx, vy, pw, ph = pred
            return TrackObservation(
                found=False,
                coasting=True,
                score=round(score, 4),
                offset_x=float(np.clip(pcx * 2.0 - 1.0, -1.0, 1.0)),
                offset_y=float(np.clip(pcy * 2.0 - 1.0, -1.0, 1.0)),
                box_norm=(
                    round(max(0.0, pcx - 0.5 * pw), 4),
                    round(max(0.0, pcy - 0.5 * ph), 4),
                    round(pw, 4),
                    round(ph, 4),
                ),
                velocity=(round(vx * 2.0, 3), round(vy * 2.0, 3)),
                scale_ratio=self.kalman.scale_ratio,
                backend=self._active_backend,
                provider=self._active_provider,
                latency_ms=round(latency_ms, 2),
            )

        return TrackObservation(
            found=False,
            coasting=False,
            score=round(score, 4),
            offset_x=None,
            offset_y=None,
            box_norm=None,
            velocity=(0.0, 0.0),
            scale_ratio=self.kalman.scale_ratio,
            backend=self._active_backend,
            provider=self._active_provider,
            latency_ms=round(latency_ms, 2),
        )
