"""Bounded per-round visual keyframe & control telemetry recorder for eye-hand sync diagnosis."""
from __future__ import annotations

import base64
from datetime import datetime
import json
from pathlib import Path
import shutil
from typing import Any


MAX_FRAMES_PER_ROUND = 60
MAX_ROUND_DIRS = 6


class LiveFrameRecorder:
    """Save compact review-boundary JPEGs and structured drive/input metadata per live round."""

    def __init__(self, root: Path | None, *, label: str = 'round'):
        self.dir: Path | None = None
        self.entries: list[dict[str, Any]] = []
        if root is None:
            return
        try:
            frames_root = Path(root) / 'frames'
            frames_root.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now().strftime('%Y%m%d_%H%M%S_%f')[:-3]
            self.dir = frames_root / f'{stamp}_{label}'
            self.dir.mkdir(parents=True, exist_ok=True)
            self._prune(frames_root)
        except OSError:
            self.dir = None

    @staticmethod
    def _prune(frames_root: Path) -> None:
        dirs = sorted(
            (p for p in frames_root.iterdir() if p.is_dir()),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        for stale in dirs[MAX_ROUND_DIRS:]:
            shutil.rmtree(stale, ignore_errors=True)

    def record(
        self,
        *,
        frame_seq: int,
        at_ms: int,
        b64_jpeg: str,
        decision_kind: str,
        summary: str,
        state: dict[str, Any],
        raw_drive: Any = None,
        inference_ms: int | None = None,
        viewport: tuple[int, int] | None = None,
    ) -> None:
        if self.dir is None or len(self.entries) >= MAX_FRAMES_PER_ROUND:
            return
        idx = len(self.entries) + 1
        img_name = f'f{idx:02d}_seq{frame_seq:05d}.jpg'
        try:
            (self.dir / img_name).write_bytes(base64.b64decode(b64_jpeg))
        except Exception:
            return
        drive_info = None
        if raw_drive is not None:
            drive_info = {
                'view': raw_drive.view,
                'keys': list(raw_drive.keys),
                'travel': bool(raw_drive.travel),
                'aim_x': raw_drive.aim_x,
                'turn_deg': raw_drive.turn_deg,
                'yaw': raw_drive.yaw,
                'pan_ms': raw_drive.pan_ms,
                'stillness_yaw': raw_drive.stillness_yaw,
                'stillness_resume': bool(raw_drive.stillness_resume),
                'keys_ms': raw_drive.keys_ms,
                'has_chunk': raw_drive.chunk is not None,
                'cues': len(raw_drive.cues),
            }
        entry = {
            'index': idx,
            'frame': frame_seq,
            'at_ms': at_ms,
            'image': img_name,
            'viewport': list(viewport) if viewport else None,
            'kind': decision_kind,
            'summary': summary,
            'inference_ms': inference_ms,
            'drive': drive_info,
            'prev_dispatched': state.get('dispatched'),
            'prev_relative_counts': state.get('relative_counts'),
            'held': state.get('held'),
            'stuck': state.get('stuck'),
            'counts_per_half': state.get('counts_per_half'),
            'counts_per_90deg': state.get('counts_per_90deg'),
            'counts_per_revolution': state.get('counts_per_revolution'),
            'stillness_stops': state.get('stillness_stops'),
        }
        self.entries.append(entry)
        self._flush()

    def _flush(self) -> None:
        if self.dir is None:
            return
        try:
            (self.dir / 'index.json').write_text(
                json.dumps({'dir': str(self.dir), 'frames': self.entries}, ensure_ascii=False, indent=2),
                encoding='utf-8',
            )
        except OSError:
            pass
