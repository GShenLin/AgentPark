"""Non-blocking background H.264 MP4 recorder driven by WGC frames."""
from __future__ import annotations

from pathlib import Path
import queue
import subprocess
import threading
import time

from ..realtime.capture import Frame


class AsyncMp4Recorder:
    """Drops overflow frames cleanly so 125Hz gameplay input never stalls during video encoding."""

    def __init__(self, out_path: str | Path, *, fps: int = 30, out_width: int = 1280) -> None:
        self.out_path = Path(out_path)
        self.fps = max(10, min(60, int(fps)))
        self.out_width = max(640, min(1920, int(out_width)))
        self._min_dt = 1.0 / float(self.fps)
        self._last_push = 0.0
        self._queue: queue.Queue[bytes | None] = queue.Queue(maxsize=45)
        self._proc: subprocess.Popen[bytes] | None = None
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._closed = False
        self.frames_written = 0
        self.error: str = ''

    def _start_proc(self, w: int, h: int) -> None:
        self.out_path.parent.mkdir(parents=True, exist_ok=True)
        if w > self.out_width:
            scale_w = (self.out_width // 2) * 2
            scale_h = max(2, (int(round(h * (self.out_width / float(w)))) // 2) * 2)
        else:
            scale_w = max(2, (w // 2) * 2)
            scale_h = max(2, (h // 2) * 2)
        cmd = [
            'ffmpeg', '-y', '-loglevel', 'error',
            '-f', 'rawvideo', '-pix_fmt', 'bgra', '-s', f'{w}x{h}', '-r', str(self.fps), '-i', '-',
            '-vf', f'scale={scale_w}:{scale_h}',
            '-c:v', 'libx264', '-preset', 'ultrafast', '-crf', '22',
            '-pix_fmt', 'yuv420p', '-movflags', '+faststart',
            str(self.out_path),
        ]
        try:
            self._proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
            )
        except Exception as exc:
            self.error = f'Failed to start ffmpeg: {exc}'
            self._closed = True
            return
        self._thread = threading.Thread(target=self._writer_loop, name='cu-mcp-mp4', daemon=True)
        self._thread.start()

    def _writer_loop(self) -> None:
        proc = self._proc
        if proc is None or proc.stdin is None:
            return
        stdin = proc.stdin
        try:
            while True:
                chunk = self._queue.get()
                if chunk is None:
                    break
                stdin.write(chunk)
                self.frames_written += 1
        except Exception as exc:
            self.error = str(exc)
        finally:
            try:
                stdin.close()
            except Exception:
                pass

    def push_frame(self, frame: Frame) -> None:
        now = time.monotonic()
        if self._closed or (now - self._last_push) < self._min_dt:
            return
        self._last_push = now
        h, w = frame.pixels.shape[:2]
        with self._lock:
            if self._closed:
                return
            if self._proc is None:
                self._start_proc(w, h)
                if self._closed:
                    return
        try:
            self._queue.put_nowait(frame.pixels.tobytes())
        except queue.Full:
            pass

    def close(self) -> dict[str, object]:
        with self._lock:
            if self._closed and self._proc is None:
                return {'path': str(self.out_path), 'frames_written': self.frames_written, 'error': self.error}
            self._closed = True
        try:
            self._queue.put(None, timeout=1.0)
        except Exception:
            pass
        if self._thread is not None:
            self._thread.join(timeout=8.0)
            self._thread = None
        if self._proc is not None:
            try:
                self._proc.wait(timeout=10.0)
            except Exception:
                self._proc.kill()
            self._proc = None
        return {
            'path': str(self.out_path),
            'exists': self.out_path.exists(),
            'frames_written': self.frames_written,
            'error': self.error,
        }
