"""Lightweight stage-timing diagnostics for ReflexEngine capture, probe, perception, and dispatch."""
from __future__ import annotations

import threading
from time import perf_counter

from ..input_send_telemetry import InputSendRecorder

SLOW_STAGE_MS = 50.0


def _age_ms(now: float, stamp: float | None) -> float | None:
    if stamp is None:
        return None
    return round(max(0.0, (now - stamp) * 1000.0), 1)


class _StageTimer:
    """Single-producer stage timer readable from any thread under a leaf lock."""

    __slots__ = ('_lock', '_started', 'count', 'slow', 'last_at', 'last_ms', 'max_ms', 'in_flight_since')

    def __init__(self, lock: threading.Lock) -> None:
        self._lock = lock
        self._started = 0.0
        self.count = 0
        self.slow = 0
        self.last_at: float | None = None
        self.last_ms = 0.0
        self.max_ms = 0.0
        self.in_flight_since: float | None = None

    def __enter__(self) -> float:
        started = perf_counter()
        self._started = started
        with self._lock:
            self.in_flight_since = started
        return started

    def __exit__(self, *_) -> None:
        finished = perf_counter()
        ms = max(0.0, (finished - self._started) * 1000.0)
        with self._lock:
            self.in_flight_since = None
            self.count += 1
            if ms > SLOW_STAGE_MS:
                self.slow += 1
            self.last_at = finished
            self.last_ms = ms
            if ms > self.max_ms:
                self.max_ms = ms


class EngineDiagnostics:
    """Leaf-lock timing tracker; never invokes callbacks or acquires other locks."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.probe = _StageTimer(self._lock)
        self.detect = _StageTimer(self._lock)
        self.check = _StageTimer(self._lock)
        self.tick = _StageTimer(self._lock)
        self.send_recorder = InputSendRecorder()
        self._last_frame_seq = 0

    def note_frame(self, frame_seq: int) -> None:
        with self._lock:
            self._last_frame_seq = frame_seq

    def snapshot(self, engine, now: float | None = None) -> dict:
        at = perf_counter() if now is None else now
        origin = getattr(engine, 'origin', 0.0)
        stream = getattr(engine, 'stream', None)
        feedback = getattr(engine, 'feedback', None)
        with self._lock:
            controls = {
                'probes': self.probe.count,
                'probe_skips': int(getattr(engine, 'probe_skips', 0)),
                'last_probe_age_ms': _age_ms(at, self.probe.last_at),
                'probe_in_flight_ms': _age_ms(at, self.probe.in_flight_since) or 0.0,
                'last_probe_ms': round(self.probe.last_ms, 1),
                'max_probe_ms': round(self.probe.max_ms, 1),
            }
            perception = {
                'detects': self.detect.count,
                'last_frame_seq': self._last_frame_seq,
                'evaluated': int(getattr(feedback, 'total', 0)) if feedback is not None else 0,
                'expired_evaluations': int(getattr(engine, 'expired_evaluations', 0)),
                'last_eval_age_ms': _age_ms(
                    at, (getattr(feedback, 'last', None) if feedback is not None else None) or (origin or None)
                ),
                'detect_in_flight_ms': _age_ms(at, self.detect.in_flight_since) or 0.0,
                'last_detect_ms': round(self.detect.last_ms, 1),
                'max_detect_ms': round(self.detect.max_ms, 1),
            }
            dispatch = {
                'checks': self.check.count,
                'last_check_ms': round(self.check.last_ms, 1),
                'max_check_ms': round(self.check.max_ms, 1),
                'check_in_flight_ms': _age_ms(at, self.check.in_flight_since) or 0.0,
                'ticks': self.tick.count,
                'slow_ticks': self.tick.slow,
                'last_tick_ms': round(self.tick.last_ms, 1),
                'max_tick_ms': round(self.tick.max_ms, 1),
                'tick_in_flight_ms': _age_ms(at, self.tick.in_flight_since) or 0.0,
            }
        capture = {
            'captured': int(getattr(stream, 'total', 0)) if stream is not None else 0,
            'stale_frames': int(getattr(stream, 'stale_frames', 0)) if stream is not None else 0,
            'last_frame_age_ms': _age_ms(at, getattr(stream, 'latest', None)) if stream is not None else None,
            'max_capture_delay_ms': round(float(getattr(stream, 'max_delay', 0.0)) * 1000.0, 1) if stream is not None else 0.0,
            'max_delivery_gap_ms': round(float(getattr(stream, 'max_delivery_gap', 0.0)) * 1000.0, 1) if stream is not None else 0.0,
        }
        return {
            'capture': capture,
            'controls': controls,
            'perception': perception,
            'dispatch': dispatch,
            'input_send': self.send_recorder.snapshot(now=at),
        }

    def safe_snapshot(self, engine, now: float | None = None) -> dict:
        try:
            return self.snapshot(engine, now)
        except Exception as exc:
            return {'diagnostics_error': f'{type(exc).__name__}: {exc}'}

    def safe_stall_suffix(self, engine, now: float) -> str:
        try:
            return f' ({format_stall_summary(self.safe_snapshot(engine, now))})'
        except Exception as exc:
            return f' (diagnostics_error={type(exc).__name__}: {exc})'


def format_stall_summary(diag: dict) -> str:
    if 'diagnostics_error' in diag:
        return f"diagnostics_error={diag['diagnostics_error']}"
    cap, ctrl, perc, disp, send = (
        diag['capture'], diag['controls'], diag['perception'], diag['dispatch'], diag['input_send'],
    )
    send_err = f",diag_err={send['diagnostics_error']}" if 'diagnostics_error' in send else ''
    send_part = (
        f"send(n={send['count']},slow={send['slow_count']},failed={send['failed_count']},"
        f"last={send['last_kind']}:{send['last_ms']}ms,max_ms={send['max_ms']}{send_err})"
    )
    parts = [
        f"eval_age_ms={perc['last_eval_age_ms']}",
        f"capture(n={cap['captured']},stale={cap['stale_frames']},age_ms={cap['last_frame_age_ms']})",
        f"controls(n={ctrl['probes']},skips={ctrl['probe_skips']},age_ms={ctrl['last_probe_age_ms']},"
        f"in_flight_ms={ctrl['probe_in_flight_ms']},max_ms={ctrl['max_probe_ms']})",
        f"perceive(eval={perc['evaluated']},expired={perc['expired_evaluations']},"
        f"in_flight_ms={perc['detect_in_flight_ms']},max_ms={perc['max_detect_ms']})",
        f"dispatch(ticks={disp['ticks']},slow={disp['slow_ticks']},"
        f"last_ms={disp['last_tick_ms']},max_ms={disp['max_tick_ms']},max_check_ms={disp['max_check_ms']})",
        send_part,
    ]
    return '; '.join(parts)
