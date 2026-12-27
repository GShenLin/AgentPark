"""ORB geometric landmark feature extraction and coherent-shift matcher (~4ms CPU)."""
from __future__ import annotations

import base64
from dataclasses import dataclass
from typing import Any

import numpy as np


def _cv2_orb() -> tuple[Any | None, Any | None]:
    try:
        import cv2

        return cv2.ORB_create(nfeatures=256, fastThreshold=8), cv2.BFMatcher(cv2.NORM_HAMMING, crossCheck=True)
    except Exception:
        return None, None


@dataclass
class OrbSignature:
    kps_xy: np.ndarray  # (N, 2) float32
    des: np.ndarray     # (N, 32) uint8
    crop_w: int
    crop_h: int

    def to_dict(self) -> dict[str, Any]:
        return {
            'kps': base64.b64encode(self.kps_xy.astype(np.float16).tobytes()).decode('ascii'),
            'des': base64.b64encode(self.des.astype(np.uint8).tobytes()).decode('ascii'),
            'n': int(self.des.shape[0]),
            'w': int(self.crop_w),
            'h': int(self.crop_h),
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> OrbSignature | None:
        try:
            n = int(raw['n'])
            w, h = int(raw['w']), int(raw['h'])
            if n < 8 or w < 16 or h < 16:
                return None
            kps = np.frombuffer(base64.b64decode(raw['kps']), dtype=np.float16).reshape(n, 2).astype(np.float32)
            des = np.frombuffer(base64.b64decode(raw['des']), dtype=np.uint8).reshape(n, 32).copy()
            return cls(kps_xy=kps, des=des, crop_w=w, crop_h=h)
        except Exception:
            return None


def extract_orb_signature(bgra: np.ndarray) -> OrbSignature | None:
    """Extract upper-65% ORB keypoints & descriptors (~4ms CPU), excluding ruler edges & lower avatar."""
    orb, _ = _cv2_orb()
    if orb is None or bgra.ndim != 3 or bgra.shape[0] < 48 or bgra.shape[1] < 64:
        return None
    fh, fw = bgra.shape[:2]
    y0 = min(18, fh // 10)
    y1 = max(y0 + 24, int(fh * 0.65))
    x0 = min(24, fw // 12)
    crop_bgr = bgra[y0:y1, x0:fw, :3]
    gray = (0.114 * crop_bgr[:, :, 0] + 0.587 * crop_bgr[:, :, 1] + 0.299 * crop_bgr[:, :, 2]).astype(np.uint8)
    kps, des = orb.detectAndCompute(gray, None)
    if des is None or len(kps) < 12:
        return None
    pts = np.asarray([kp.pt for kp in kps], dtype=np.float32)
    return OrbSignature(kps_xy=pts, des=des, crop_w=gray.shape[1], crop_h=gray.shape[0])


def match_orb_signatures(cur: OrbSignature | None, ref: OrbSignature | None) -> tuple[int, float, float]:
    """Return (coherent_inliers, median_dx_px, median_dy_px) between current and reference landmark."""
    _, bf = _cv2_orb()
    if bf is None or cur is None or ref is None or len(cur.des) < 12 or len(ref.des) < 12:
        return 0, 0.0, 0.0
    matches = [m for m in bf.match(cur.des, ref.des) if m.distance <= 52]
    if len(matches) < 8:
        return 0, 0.0, 0.0
    p1 = np.asarray([cur.kps_xy[m.queryIdx] for m in matches], dtype=np.float32)
    p2 = np.asarray([ref.kps_xy[m.trainIdx] for m in matches], dtype=np.float32)
    dxs = p1[:, 0] - p2[:, 0]
    dys = p1[:, 1] - p2[:, 1]
    mdx, mdy = float(np.median(dxs)), float(np.median(dys))
    inliers = int(np.sum((np.abs(dxs - mdx) <= 45.0) & (np.abs(dys - mdy) <= 35.0)))
    return inliers, round(mdx, 1), round(mdy, 1)
