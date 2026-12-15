"""Read-only, bounded visual evidence. Frame numbers are not input credentials."""
from __future__ import annotations

import base64
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
import io
import json
from pathlib import Path
import time
import uuid
import zipfile

from .contracts import ComputerUseError
from .frame_diff import downscale_luma, mean_abs_diff, prepare_display_image


@dataclass(frozen=True)
class Sample:
    seq: int
    at_ms: int
    utc: str
    width: int
    height: int
    delta: float | None
    capture_ms: int
    encode_ms: int
    jpeg: bytes
    bounds: tuple[int, int, int, int] | None = None
    controls: dict | None = None

    def metadata(self) -> dict:
        data = dict(seq=self.seq, at_ms=self.at_ms, utc=self.utc, width=self.width, height=self.height,
                    delta=self.delta, capture_ms=self.capture_ms, encode_ms=self.encode_ms)
        if self.controls is not None:
            data['controls'] = self.controls
        return data

    def label(self) -> str:
        label = f'+{self.at_ms} ms since observation began'
        if self.controls is not None:
            label += '; input at capture start (not proof of response): ' + json.dumps(self.controls, separators=(',', ':'))
        return label

    def encoded(self) -> str:
        return base64.b64encode(self.jpeg).decode('ascii')


def encode_frame(image, seq: int, origin: float, started: float, captured: float,
                 previous: bytes | None, bounds, controls=None) -> tuple[Sample, bytes]:
    utc = datetime.now(timezone.utc).isoformat(timespec='milliseconds')
    scaled, _ = prepare_display_image(image, 'fast')
    thumb = downscale_luma(scaled)
    delta = None if previous is None else round(mean_abs_diff(previous, thumb), 3)
    buf = io.BytesIO()
    scaled.save(buf, format='JPEG', quality=80)
    return Sample(seq, round((captured-origin)*1000), utc, *scaled.size, delta,
                  round((captured-started)*1000), round((time.perf_counter()-captured)*1000),
                  buf.getvalue(), bounds, controls), thumb


class Timeline:
    """Single producer, callers serialize snapshot/append under their session condition."""

    def __init__(self, retention_sec: int, byte_limit: int = 32 * 1024**2):
        self.frames: deque[Sample] = deque()
        self.retention_ms = retention_sec * 1000
        self.byte_limit = byte_limit
        self.size = 0
        self.total = 0

    def append(self, frame: Sample) -> None:
        if len(frame.jpeg) > self.byte_limit:
            raise ComputerUseError('Frame exceeds observation memory budget.')
        self.frames.append(frame)
        self.total += 1
        self.size += len(frame.jpeg)
        while self.frames[0].at_ms < frame.at_ms - self.retention_ms or self.size > self.byte_limit:
            self.size -= len(self.frames.popleft().jpeg)

    def stats(self) -> dict:
        info = dict(total_frames=self.total, retained=len(self.frames), bytes=self.size,
                    evicted=self.total-len(self.frames))
        if self.frames:
            first, last = self.frames[0], self.frames[-1]
            span = last.at_ms - first.at_ms
            info.update(oldest_seq=first.seq, latest=last.metadata(), span_ms=span,
                        effective_fps=round(1000*(len(self.frames)-1)/span, 2) if span else None)
        return info

    def interval(self, seconds: int, end_seq: int = 0) -> list[Sample]:
        if not self.frames:
            raise ComputerUseError('No captured frames available.')
        last = self.frames[-1] if not end_seq else next((x for x in self.frames if x.seq == end_seq), None)
        if last is None:
            raise ComputerUseError('Requested end_seq has expired or is not yet captured.')
        return [x for x in self.frames if x.seq <= last.seq and x.at_ms >= last.at_ms - seconds*1000]


def select_samples(frames: list[Sample], limit: int, keyframes: bool) -> list[Sample]:
    if len(frames) <= limit:
        return frames
    if limit == 1:
        return frames[-1:]
    if keyframes:
        # A short click may not change luminance. Keep its first following frame ahead of visual peaks.
        def priority(frame):
            events = frame.controls['events'] if frame.controls else []
            edges = [e for e in events if e['control'] not in ('mouse_move', 'move_relative')]
            return (bool(edges), len(edges), bool(frame.controls and frame.controls.get('focus_changed')),
                    bool(events),
                    -1.0 if frame.delta is None else frame.delta)
        peaks = sorted(frames[1:-1], key=priority, reverse=True)[:limit-2]
        return [frames[0], *sorted(peaks, key=lambda x: x.seq), frames[-1]]
    return [frames[round(i*(len(frames)-1)/(limit-1))] for i in range(limit)]


def export_evidence(directory: Path, frames: list[Sample], window_id: int, cancel) -> Path:
    from src.runtime_cancellation import raise_if_cancel_requested
    path = directory / f'window-evidence-{uuid.uuid4().hex}.zip'
    with path.open('xb') as output:
        try:
            with zipfile.ZipFile(output, 'w') as archive:
                for frame in frames:
                    raise_if_cancel_requested(cancel)
                    archive.writestr(f'{frame.seq:06}.jpg', frame.jpeg)
                archive.writestr('timeline.json', json.dumps({
                    'window_id': window_id, 'frames': [frame.metadata() for frame in frames],
                }, indent=2))
        except BaseException:
            output.close()
            path.unlink(missing_ok=True)
            raise
    return path
