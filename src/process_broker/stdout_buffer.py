"""Bounded monotonic stdout ring buffer shared by Process Broker subscribers."""
from __future__ import annotations

from collections import deque
import itertools

MAX_BUFFER_EVENTS = 16384
MAX_BUFFER_BYTES = 64 * 1024 * 1024


class StdoutRingBuffer:
    """Store contiguous stdout lines with sequence numbers and bounded count/byte retention."""

    def __init__(
        self,
        *,
        max_events: int = MAX_BUFFER_EVENTS,
        max_bytes: int = MAX_BUFFER_BYTES,
    ) -> None:
        if max_events <= 0 or max_bytes <= 0:
            raise ValueError("StdoutRingBuffer limits must be positive integers.")
        self.max_events = int(max_events)
        self.max_bytes = int(max_bytes)
        self._events: deque[tuple[int, str, int]] = deque()
        self._bytes = 0
        self.last_seq = 0
        self.min_seq = 1
        self.evicted_any = False

    def __len__(self) -> int:
        return len(self._events)

    @property
    def buffered_bytes(self) -> int:
        return self._bytes

    def append(self, line: str, *, encoded_bytes: int | None = None) -> int:
        line_bytes = len(line.encode("utf-8")) if encoded_bytes is None else int(encoded_bytes)
        self.last_seq += 1
        seq = self.last_seq
        self._events.append((seq, line, line_bytes))
        self._bytes += line_bytes
        while len(self._events) > self.max_events or self._bytes > self.max_bytes:
            _, _, evicted_bytes = self._events.popleft()
            self.evicted_any = True
            self._bytes = max(0, self._bytes - evicted_bytes)
        self.min_seq = self._events[0][0] if self._events else self.last_seq + 1
        return seq

    def gap_for(self, after_seq: int) -> dict[str, int] | None:
        if self.evicted_any and int(after_seq) + 1 < self.min_seq:
            return {"requested_after_seq": int(after_seq), "first_available_seq": int(self.min_seq)}
        return None

    def slice_after(self, after_seq: int, *, limit: int | None = None) -> list[tuple[int, str]]:
        if not self._events or self.last_seq <= after_seq:
            return []
        first_seq = self._events[0][0]
        start_idx = max(0, (int(after_seq) + 1) - first_seq)
        if start_idx >= len(self._events):
            return []
        end_idx = len(self._events) if limit is None else min(len(self._events), start_idx + int(limit))
        return [(seq, line) for seq, line, _ in itertools.islice(self._events, start_idx, end_idx)]
