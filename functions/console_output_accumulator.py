"""Bounded-memory rolling stream accumulator with 0o600 temp-file spilling."""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import os
import secrets
import tempfile
import threading


def _clamp_utf8_start(data: bytes) -> bytes:
    """Drop leading UTF-8 continuation bytes (0b10xxxxxx) after tail slicing."""
    idx = 0
    limit = min(len(data), 4)
    while idx < limit and (data[idx] & 0xC0) == 0x80:
        idx += 1
    return data[idx:]


def _clamp_utf8_end(data: bytes) -> bytes:
    """Drop trailing incomplete multi-byte UTF-8 sequence after head slicing."""
    n = len(data)
    if n == 0:
        return data
    # Walk back at most 3 continuation bytes to inspect the lead byte.
    idx = n - 1
    while idx > max(0, n - 4) and (data[idx] & 0xC0) == 0x80:
        idx -= 1
    lead = data[idx]
    if lead < 0x80:
        return data
    if (lead & 0xE0) == 0xC0:
        expected = 2
    elif (lead & 0xF0) == 0xE0:
        expected = 3
    elif (lead & 0xF8) == 0xF0:
        expected = 4
    else:
        return data[:idx]
    return data if (n - idx) >= expected else data[:idx]


@dataclass(frozen=True)
class BoundedStreamSnapshot:
    raw_bytes: bytes
    head_bytes: bytes
    tail_bytes: bytes
    total_bytes: int
    total_lines: int
    spilled: bool
    spill_path: str | None


class BoundedStreamAccumulator:
    """Keeps RAM strictly O(max_bytes) while streaming overflow to a 0o600 spill file.

    Exposes list-like monotonic `len()` and slicing (`[start:stop]`, `[-N:]`) so
    incremental consumers (like PytestProgressWatchdog and live tail previews)
    work seamlessly even after older chunks are evicted from RAM.
    """

    def __init__(
        self,
        *,
        max_bytes: int,
        stream_name: str,
        spill_dir: str | None = None,
    ) -> None:
        if max_bytes <= 0:
            raise ValueError("max_bytes must be positive")
        self.max_bytes = int(max_bytes)
        self.head_budget = max(4096, self.max_bytes // 4)
        self.tail_budget = self.max_bytes
        self.stream_name = "".join(ch if ch.isalnum() else "_" for ch in str(stream_name or "stream")) or "stream"
        self.spill_dir = spill_dir

        self._lock = threading.Lock()
        self._head = bytearray()
        self._tail_chunks: deque[bytes] = deque()
        self._tail_bytes = 0
        self._total_chunks = 0
        self._evicted_chunks = 0
        self.total_bytes = 0
        self.total_lines = 0
        self.spilled = False
        self.spill_path: str | None = None
        self._spill_fd: int | None = None
        self._spill_failed = False

    def append(self, chunk: bytes) -> None:
        if not chunk:
            return
        with self._lock:
            self.total_bytes += len(chunk)
            self.total_lines += chunk.count(b"\n")
            if len(self._head) < self.head_budget:
                need = self.head_budget - len(self._head)
                self._head.extend(chunk[:need])

            self._tail_chunks.append(chunk)
            self._tail_bytes += len(chunk)
            self._total_chunks += 1

            if not self.spilled and self.total_bytes > self.max_bytes:
                self._open_spill_and_flush_existing()
            elif self.spilled and self._spill_fd is not None:
                self._write_spill_bytes(chunk)

            # Evict oldest tail chunks once spilled, keeping rolling memory strictly bounded.
            if self.spilled:
                while len(self._tail_chunks) > 1 and (self._tail_bytes - len(self._tail_chunks[0])) >= self.tail_budget:
                    dropped = self._tail_chunks.popleft()
                    self._tail_bytes -= len(dropped)
                    self._evicted_chunks += 1

    def __len__(self) -> int:
        with self._lock:
            return self._total_chunks

    def __getitem__(self, item):
        with self._lock:
            if isinstance(item, slice):
                start, stop, step = item.indices(self._total_chunks)
                if step != 1:
                    return list(self._tail_chunks)[item]
                adj_start = max(0, start - self._evicted_chunks)
                adj_stop = max(0, stop - self._evicted_chunks)
                if adj_start >= adj_stop:
                    return []
                chunks_list = list(self._tail_chunks)
                return chunks_list[adj_start:adj_stop]
            idx = item if item >= 0 else self._total_chunks + item
            adj = idx - self._evicted_chunks
            if adj < 0 or adj >= len(self._tail_chunks):
                raise IndexError("chunk index out of rolling window")
            return self._tail_chunks[adj]

    def finalize(self) -> BoundedStreamSnapshot:
        with self._lock:
            self._close_spill()
            if not self.spilled:
                raw = b"".join(self._tail_chunks)
                return BoundedStreamSnapshot(
                    raw_bytes=raw,
                    head_bytes=raw,
                    tail_bytes=raw,
                    total_bytes=self.total_bytes,
                    total_lines=self.total_lines,
                    spilled=False,
                    spill_path=None,
                )
            tail_joined = b"".join(self._tail_chunks)
            if len(tail_joined) > self.tail_budget:
                tail_joined = tail_joined[-self.tail_budget:]
            head_safe = _clamp_utf8_end(bytes(self._head))
            tail_safe = _clamp_utf8_start(tail_joined)
            return BoundedStreamSnapshot(
                raw_bytes=b"",
                head_bytes=head_safe,
                tail_bytes=tail_safe,
                total_bytes=self.total_bytes,
                total_lines=self.total_lines,
                spilled=True,
                spill_path=self.spill_path if not self._spill_failed else None,
            )

    def _open_spill_and_flush_existing(self) -> None:
        self.spilled = True
        directory = self.spill_dir or tempfile.gettempdir()
        try:
            os.makedirs(directory, exist_ok=True)
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
            if hasattr(os, "O_BINARY"):
                flags |= os.O_BINARY
            for _ in range(8):
                candidate = os.path.join(
                    directory,
                    f"agentpark-{self.stream_name}-{secrets.token_hex(8)}.log",
                )
                try:
                    fd = os.open(candidate, flags, 0o600)
                except FileExistsError:
                    continue
                self._spill_fd = fd
                self.spill_path = candidate
                break
            if self._spill_fd is None:
                self._spill_failed = True
                return
            for existing in self._tail_chunks:
                self._write_spill_bytes(existing)
        except OSError:
            self._abort_spill()

    def _write_spill_bytes(self, data: bytes) -> None:
        if self._spill_fd is None or not data:
            return
        try:
            view = memoryview(data)
            written = 0
            while written < len(view):
                n = os.write(self._spill_fd, view[written:])
                if n <= 0:
                    raise OSError("short write to spill file")
                written += n
        except OSError:
            self._abort_spill()

    def _abort_spill(self) -> None:
        self._spill_failed = True
        path = self.spill_path
        self._close_spill()
        self.spill_path = None
        if path:
            try:
                os.remove(path)
            except OSError:
                pass

    def _close_spill(self) -> None:
        if self._spill_fd is not None:
            try:
                os.close(self._spill_fd)
            except OSError:
                pass
            self._spill_fd = None


__all__ = ["BoundedStreamAccumulator", "BoundedStreamSnapshot"]
