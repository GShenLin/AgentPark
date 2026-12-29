"""Bounded, size-rotating async batch writer for high-volume graph event logs."""
from __future__ import annotations

import atexit
import json
import os
import sys
import threading
import time
from collections import OrderedDict
from weakref import WeakValueDictionary

from src.file_transaction import canonical_path_key, run_with_interprocess_lock
from src.native import jsonl as _native_jsonl
from src.node_storage.secure_fs import ensure_private_dir, harden_new_file, open_private_file, precreate_private_file

DEFAULT_MAX_BYTES = 20 * 1024 * 1024
DEFAULT_BACKUP_COUNT = 3
DEFAULT_FLUSH_INTERVAL_SECONDS = 0.025
DEFAULT_BATCH_LINES = 64
DEFAULT_BATCH_BYTES = 256 * 1024
DEFAULT_MAX_QUEUED_LINES = 20_000


def _rotate_file_python(path: str, backup_count: int) -> None:
    if backup_count <= 0:
        try:
            os.remove(path)
        except FileNotFoundError:
            pass
        return
    oldest = f"{path}.{backup_count}"
    if os.path.exists(oldest):
        os.remove(oldest)
    for idx in range(backup_count - 1, 0, -1):
        src = f"{path}.{idx}"
        dst = f"{path}.{idx + 1}"
        if os.path.exists(src):
            os.replace(src, dst)
    if os.path.exists(path):
        os.replace(path, f"{path}.1")


def _write_batch_unlocked(path: str, data: bytes, *, max_bytes: int, backup_count: int) -> bool:
    if not data:
        return False
    parent = os.path.dirname(path)
    if parent:
        ensure_private_dir(parent)
    native_fn = _native_jsonl.append_jsonl_batch_rotating
    if native_fn is not None:
        existed = os.path.exists(path)
        if not existed:
            precreate_private_file(path)
        rotated = bool(native_fn(path, data, max_bytes, backup_count))
        if not existed or rotated:
            harden_new_file(path)
        return rotated

    rotated = False
    if max_bytes > 0 and os.path.exists(path):
        current_len = os.path.getsize(path)
        if current_len > 0 and current_len + len(data) > max_bytes:
            _rotate_file_python(path, backup_count)
            rotated = True
    with open_private_file(path, "ab") as handle:
        handle.write(data)
    return rotated


class RotatingAsyncEventLog:
    """Coalesces JSONL appends in memory and flushes rotated batches asynchronously."""

    def __init__(
        self,
        *,
        max_bytes: int = DEFAULT_MAX_BYTES,
        backup_count: int = DEFAULT_BACKUP_COUNT,
        flush_interval_seconds: float = DEFAULT_FLUSH_INTERVAL_SECONDS,
        batch_lines: int = DEFAULT_BATCH_LINES,
        batch_bytes: int = DEFAULT_BATCH_BYTES,
        max_queued_lines: int = DEFAULT_MAX_QUEUED_LINES,
    ) -> None:
        self.max_bytes = max(0, int(max_bytes))
        self.backup_count = max(0, int(backup_count))
        self.flush_interval_seconds = max(0.001, float(flush_interval_seconds))
        self.batch_lines = max(1, int(batch_lines))
        self.batch_bytes = max(1024, int(batch_bytes))
        self.max_queued_lines = max(1, int(max_queued_lines))

        self._cond = threading.Condition()
        self._pending: OrderedDict[str, list[bytes]] = OrderedDict()
        self._queued_lines = 0
        self._queued_bytes = 0
        self._enqueue_seq = 0
        self._flushed_seq = 0
        self._flush_requested = False
        self._closed = False
        self._worker: threading.Thread | None = None
        self._file_locks: WeakValueDictionary[str, threading.Lock] = WeakValueDictionary()
        self._file_locks_guard = threading.Lock()
        self.flush_error_count = 0
        self.last_error: str = ""

    def _ensure_worker_locked(self) -> None:
        if self._worker is not None and self._worker.is_alive():
            return
        worker = threading.Thread(target=self._run_worker, name="agentpark-event-log-writer", daemon=True)
        self._worker = worker
        worker.start()

    def enqueue(self, file_path: str, payload: dict) -> None:
        if not file_path:
            return
        encoded = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        should_backpressure = False
        with self._cond:
            if self._closed:
                # Fall back to direct write if called late during interpreter teardown.
                pass
            else:
                bucket = self._pending.get(file_path)
                if bucket is None:
                    bucket = []
                    self._pending[file_path] = bucket
                bucket.append(encoded)
                self._queued_lines += 1
                self._queued_bytes += len(encoded)
                self._enqueue_seq += 1
                self._ensure_worker_locked()
                if self._queued_lines >= self.batch_lines or self._queued_bytes >= self.batch_bytes:
                    self._cond.notify_all()
                elif self._queued_lines == 1:
                    self._cond.notify_all()
                should_backpressure = self._queued_lines >= self.max_queued_lines
        if self._closed:
            self._write_path_batch(file_path, encoded)
            return
        if should_backpressure:
            self.flush()

    def flush(self, timeout: float = 5.0) -> bool:
        with self._cond:
            target_seq = self._enqueue_seq
            if self._flushed_seq >= target_seq:
                return True
            self._ensure_worker_locked()
            self._flush_requested = True
            self._cond.notify_all()
            deadline = time.monotonic() + max(0.05, float(timeout))
            while self._flushed_seq < target_seq:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._cond.wait(timeout=remaining)
            return True

    def close(self, timeout: float = 5.0) -> None:
        self.flush(timeout=timeout)
        with self._cond:
            self._closed = True
            self._cond.notify_all()
            worker = self._worker
        if worker is not None and worker.is_alive() and worker is not threading.current_thread():
            worker.join(timeout=timeout)

    def _run_worker(self) -> None:
        while True:
            batches: list[tuple[str, bytes]] = []
            batch_target_seq = 0
            with self._cond:
                while not self._pending and not self._closed:
                    self._cond.wait(timeout=0.5)
                if not self._pending and self._closed:
                    return
                if (
                    not self._flush_requested
                    and not self._closed
                    and self._queued_lines < self.batch_lines
                    and self._queued_bytes < self.batch_bytes
                ):
                    self._cond.wait(timeout=self.flush_interval_seconds)
                if self._pending:
                    batches = [(path, b"".join(chunks)) for path, chunks in self._pending.items()]
                    self._pending.clear()
                    self._queued_lines = 0
                    self._queued_bytes = 0
                    batch_target_seq = self._enqueue_seq
                    self._flush_requested = False

            for file_path, data in batches:
                try:
                    self._write_path_batch(file_path, data)
                except Exception as exc:
                    self.flush_error_count += 1
                    self.last_error = f"{type(exc).__name__}: {exc}"
                    print(
                        f"[RotatingAsyncEventLog] failed writing {file_path}: {self.last_error}",
                        file=sys.stderr,
                    )

            with self._cond:
                if batch_target_seq > self._flushed_seq:
                    self._flushed_seq = batch_target_seq
                self._cond.notify_all()

    def _write_path_batch(self, file_path: str, data: bytes) -> None:
        lock_path = file_path + ".lock"
        lock_key = canonical_path_key(lock_path)
        with self._file_locks_guard:
            local_lock = self._file_locks.get(lock_key)
            if local_lock is None:
                local_lock = threading.Lock()
                self._file_locks[lock_key] = local_lock
        with local_lock:
            run_with_interprocess_lock(
                lock_path,
                lambda: _write_batch_unlocked(
                    file_path,
                    data,
                    max_bytes=self.max_bytes,
                    backup_count=self.backup_count,
                ),
            )


_GRAPH_EVENT_LOG_WRITER = RotatingAsyncEventLog()
atexit.register(_GRAPH_EVENT_LOG_WRITER.flush)


def enqueue_graph_event_jsonl(file_path: str, payload: dict) -> None:
    _GRAPH_EVENT_LOG_WRITER.enqueue(file_path, payload)


def flush_graph_event_logs(timeout: float = 5.0) -> bool:
    return _GRAPH_EVENT_LOG_WRITER.flush(timeout=timeout)
