"""Sorted per-frame raw cue diagnostics journal with explicit-empty support and frame-window trimming."""
from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections.abc import Sequence

from .horizon_contracts import copy_journal_entry

DEFAULT_MAX_DIAGNOSTIC_ENTRIES = 2048


class CueDiagnosticsJournal:
    """Retain raw per-frame cue diagnostics keyed by sample seq, trimmed by the retained frame window.

    Supports out-of-order insertion by seq without overwriting a newer latest snapshot, preserves
    explicit empty diagnostics (e.g. when a policy removes cues), and releases evicted frames on trim.
    Callers must hold the owning CueEventJournal lock.
    """

    def __init__(self, *, max_entries: int = DEFAULT_MAX_DIAGNOSTIC_ENTRIES):
        if isinstance(max_entries, bool) or not isinstance(max_entries, int) or max_entries <= 0:
            raise ValueError(f'max_entries must be a positive int, got {max_entries!r}.')
        self.max_entries = max_entries
        self._seqs: list[int] = []
        self._rows: list[tuple[int, int, tuple[dict, ...]]] = []
        self._latest: tuple[int, int, tuple[dict, ...]] | None = None
        self._min_seq: int | None = None
        self._evicted = False

    def __len__(self) -> int:
        return len(self._seqs)

    def clear(self) -> None:
        self._seqs.clear()
        self._rows.clear()
        self._latest = None
        self._min_seq = None
        self._evicted = False

    def record(self, seq: int, policy: int, raw_diagnostics: Sequence[dict]) -> bool:
        """Record immutable raw diagnostics (including explicit empty) at sample seq and policy."""
        if seq < 0:
            return False
        frozen = tuple(copy_journal_entry(r) for r in raw_diagnostics) if raw_diagnostics else ()
        entry = (seq, policy, frozen)
        if self._latest is None or seq >= self._latest[0]:
            self._latest = entry
        if self._min_seq is not None and seq < self._min_seq:
            return False
        if not self._seqs or seq > self._seqs[-1]:
            self._seqs.append(seq)
            self._rows.append(entry)
        else:
            idx = bisect_left(self._seqs, seq)
            if idx < len(self._seqs) and self._seqs[idx] == seq:
                self._rows[idx] = entry
            else:
                self._seqs.insert(idx, seq)
                self._rows.insert(idx, entry)
        overflow = len(self._seqs) - self.max_entries
        if overflow > 0:
            del self._seqs[:overflow]
            del self._rows[:overflow]
            self._evicted = True
        return True

    def trim(self, min_seq: int) -> int:
        """Drop all diagnostic snapshots strictly older than `min_seq` while keeping newest `_latest`."""
        if self._min_seq is None or min_seq > self._min_seq:
            self._min_seq = min_seq
        cut = bisect_left(self._seqs, min_seq)
        if cut <= 0:
            return 0
        del self._seqs[:cut]
        del self._rows[:cut]
        self._evicted = True
        return cut

    def at(self, seq: int) -> tuple[int, tuple[dict, ...]] | None:
        """Return `(policy, raw_diagnostics)` for the newest retained entry with `rec_seq <= seq`."""
        idx = bisect_right(self._seqs, seq) - 1
        if idx < 0:
            return None
        _, policy, raw = self._rows[idx]
        return policy, raw

    def latest(self) -> tuple[int, tuple[dict, ...]] | None:
        """Return `(policy, raw_diagnostics)` for the highest-seq recorded diagnostic snapshot."""
        if self._latest is None:
            return None
        _, policy, raw = self._latest
        return policy, raw
