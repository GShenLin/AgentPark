"""Lifecycle helpers for EpisodeFrameTraceRecorder: storage init, meta/stats snapshots, close, and attach."""
from __future__ import annotations

from datetime import datetime
import os
from pathlib import Path
import threading
from time import perf_counter
from typing import Any

from .frame_trace_format import (
    SampleTraceItem,
    build_meta_payload,
    build_player_window,
)
from .frame_trace_storage import (
    DEFAULT_REPLACE_TIMEOUT_SEC,
    RollingJpegStore,
    RollingJsonlLog,
    allocate_trace_dir,
    is_link_or_reparse,
    prune_owned_trace_dirs,
)


def init_recorder_storage(rec: Any, run_root: Path | None) -> None:
    """Initialize trace directory, rolling logs, decision channel, prune stale dirs, and start writer."""
    if run_root is None:
        rec._status, rec._last_error, rec._closed, rec._writer_exited = 'unavailable', 'no_run_root', True, True
        rec._writer_done.set()
        return
    try:
        traces_root = Path(run_root) / 'frame_traces'
        if os.path.lexists(traces_root) and is_link_or_reparse(traces_root):
            raise OSError('Refusing to trace into symlink or reparse directory: frame_traces')
        traces_root.mkdir(parents=True, exist_ok=True)
        rec.dir = allocate_trace_dir(traces_root, rec._label)
        images_dir = rec.dir / 'images'
        images_dir.mkdir(exist_ok=True)
        rec._jpeg_store = RollingJpegStore(images_dir, max_jpegs=rec._max_frames, max_bytes=rec._max_bytes)
        rec._frames_log = RollingJsonlLog(
            rec.dir, 'frames', max_rows_per_segment=rec._max_frames, max_segments=rec._max_segments,
            is_link_fn=is_link_or_reparse, on_segments_changed=rec._publish_frame_segments,
        )
        rec._inputs_log = RollingJsonlLog(
            rec.dir, 'inputs', max_rows_per_segment=rec._max_edges, max_segments=rec._max_segments,
            is_link_fn=is_link_or_reparse, on_segments_changed=rec._publish_input_segments,
        )
        rec._decisions.open(rec.dir, on_segments_changed=rec._publish_decision_segments)
        rec._write_meta_atomic()
        prune_errs = prune_owned_trace_dirs(traces_root, rec.dir, rec._max_trace_dirs)
        if prune_errs:
            rec._record_prune_errors(prune_errs)
            rec._write_meta_atomic()
        rec._thread = threading.Thread(target=rec._run_writer, name=f'frame-trace-{rec._label}', daemon=True)
        rec._thread.start()
    except OSError as exc:
        rec._close_logs()
        rec.dir = rec._jpeg_store = None
        rec._decisions.reset_stream()
        rec._status = 'error'
        rec._last_error = f'{type(exc).__name__}: {exc}'
        rec._counts['write_errors'] += 1
        rec._closed = rec._writer_exited = True
        rec._writer_done.set()


def snapshot_recorder_meta(rec: Any) -> dict[str, Any]:
    with rec._lock:
        return build_meta_payload(
            session_id=rec._session_id, pid=os.getpid(), status=rec._status,
            writer_active=not rec._writer_exited, label=rec._label,
            application=rec._application, started_at=rec._started_at, finished_at=rec._finished_at,
            close_reason=rec._close_reason, viewport=rec._viewport, max_trace_dirs=rec._max_trace_dirs,
            max_frames=rec._max_frames, max_bytes=rec._max_bytes, max_edges=rec._max_edges,
            max_segments=rec._max_segments, queue_size=rec._queue_size,
            max_decisions=rec._decisions.max_decisions, max_decision_bytes=rec._decisions.max_decision_bytes,
            decision_queue_size=rec._decisions.queue_size,
            frames_segments=list(rec._frame_segments), inputs_segments=list(rec._input_segments),
            decisions_segments=rec._decisions.published_segments,
            decisions_summary=rec._decisions.summary_locked(rec._counts),
            counts=dict(rec._counts), last_frame=rec._last_frame, last_ms=rec._last_ms,
            last_error=rec._last_error, prune_errors=list(rec._prune_errors),
            player_interference=rec._player_interference,
        )


def snapshot_recorder_stats(rec: Any) -> dict[str, Any]:
    with rec._lock:
        out = {
            'enabled': True, 'status': rec._status,
            'dir': str(rec.dir) if rec.dir is not None else None,
            'meta_path': str(rec.dir / 'meta.json') if rec.dir is not None else None,
            'close_reason': rec._close_reason, 'counts': dict(rec._counts),
            'decisions': rec._decisions.summary_locked(rec._counts),
            'last_frame': rec._last_frame, 'last_ms': rec._last_ms, 'last_error': rec._last_error,
        }
        if rec._prune_errors:
            out['prune_errors'] = list(rec._prune_errors)
        return out


def run_recorder_writer(rec: Any) -> None:
    """Background writer loop: drains batches, flushes meta atomically, and reconciles on late exit."""
    try:
        while True:
            rec._has_work.wait(rec._meta_interval)
            rec._has_work.clear()
            with rec._lock:
                if rec._abort:
                    break
            batch = rec._pop_batch()
            if batch:
                rec._write_batch(batch)
                with rec._lock:
                    if (rec._decisions.queue or rec._queue) and not rec._abort:
                        rec._has_work.set()
            now = perf_counter()
            with rec._lock:
                if rec._abort:
                    break
            if rec._dirty and (rec._meta_flush_now or rec._last_meta_flush == 0.0 or now - rec._last_meta_flush >= rec._meta_interval):
                if rec._write_meta_atomic(respect_abort=True):
                    rec._dirty = False
                    rec._meta_flush_now = False
                rec._last_meta_flush = now
            with rec._lock:
                if rec._abort or (rec._closing and not rec._decisions.queue and not rec._queue):
                    break
    except BaseException as exc:
        rec._record_error(exc)
        with rec._lock:
            rec._decisions.abort_queue_locked(rec._counts, reason='error')
    finally:
        rec._close_logs()
        with rec._lock:
            if rec._abort or rec._closing:
                rec._decisions.abort_queue_locked(rec._counts, reason='timeout' if rec._timed_out else 'error')
            rec._writer_exited = True
            if rec._counts['write_errors'] > 0 or rec._timed_out:
                rec._status = 'error'
            if rec._timed_out:
                rec._last_error = 'writer_drain_timeout'
            need_late_finalize = rec._closed or rec._abort
        if need_late_finalize and rec.dir is not None:
            rec._write_meta_atomic(respect_abort=False)
        rec._writer_done.set()


def close_recorder(
    rec: Any,
    *,
    reason: str = 'normal',
    player_trace=None,
    inputs_truncated: bool = False,
    timeout_sec: float = 3.0,
) -> dict[str, Any]:
    """Bounded, idempotent shutdown: writer owns handle close; reconciles meta after late exit."""
    with rec._lock:
        already_closed = rec._closed
        if not already_closed:
            rec._closing, rec._close_reason = True, reason
            if inputs_truncated:
                rec._counts['inputs_truncated'] = True
    if already_closed:
        return rec.stats()

    rec._has_work.set()
    drained = rec._writer_done.wait(timeout=max(0.0, float(timeout_sec)))
    with rec._lock:
        if not drained and rec._writer_exited:
            drained = True
        if not drained:
            rec._abort = True
            rec._timed_out = True
            rec._counts['write_errors'] += 1
            rec._last_error = 'writer_drain_timeout'
        rec._decisions.abort_queue_locked(rec._counts, reason='timeout' if not drained else 'error')
        if rec._queue:
            for leftover in rec._queue:
                rec._counts['dropped_samples' if isinstance(leftover, SampleTraceItem) else 'dropped_edges'] += 1
            rec._queue.clear()
        first_ms, last_ms = rec._first_ms, rec._last_ms
        rec._finished_at = datetime.now().isoformat(timespec='milliseconds')
        rec._status = 'error' if (rec._counts['write_errors'] > 0 or rec._timed_out) else 'closed'
        rec._closed = True
    if not drained:
        rec._has_work.set()

    if player_trace is not None and first_ms is not None and last_ms is not None:
        tail, _ = build_player_window(player_trace, first_ms, last_ms)
        with rec._lock:
            rec._player_interference = tail
    if rec.dir is not None:
        if drained:
            rec._write_meta_atomic(block_for_lock=True)
        else:
            rec._write_meta_atomic(
                block_for_lock=False,
                replace_timeout_sec=min(DEFAULT_REPLACE_TIMEOUT_SEC, max(0.01, float(timeout_sec) / 2.0)),
            )
    return rec.stats()


def attach_episode_trace_impl(
    recorder_cls,
    attempt,
    scope,
    run_root: Path | None = None,
    *,
    label: str = '',
    application: str = '',
):
    episode = getattr(attempt, 'episode', None)
    options = getattr(attempt, 'options', None)
    if episode is None or not getattr(options, 'trace_frames', False):
        return None
    if run_root is None:
        archive_path = getattr(getattr(attempt, 'archive', None), 'path', None)
        if archive_path is not None:
            run_root = archive_path.parent.parent / 'runs' / archive_path.stem
            application = application or archive_path.stem
    if not label:
        strategy = getattr(attempt, 'strategy', None)
        label = f'r{strategy.number + 1}' if strategy is not None and hasattr(strategy, 'number') else 'round'
    if run_root is None:
        episode.attach_trace(None, unavailable_reason='no_run_root')
        return None
    area = getattr(scope, 'area', None)
    viewport = (int(area.width), int(area.height)) if area is not None else None
    recorder = recorder_cls(run_root, label=label, application=application, viewport=viewport)
    episode.attach_trace(recorder)
    return recorder
