"""Incremental per-entry versioned timeline for guard opportunities, bounded by frame retention."""
from __future__ import annotations

from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass, field

from .horizon_contracts import copy_journal_entry

DEFAULT_MAX_VERSIONS_PER_ENTRY = 8
DEFAULT_MAX_RETAINED_ENTRIES = 2048


@dataclass(slots=True)
class _EntryRecord:
    entry_id: int
    entry: dict
    frame: int
    versions: deque[tuple[int, dict]] = field(default_factory=deque)


class OpportunityTimeline:
    """Retain per-entry incremental opportunity versions trimmed by the retained frame window.

    Callers hold the owning GuardJournal lock during record/trim/select, then materialize
    caller-isolated copies outside the lock. Each entry stores only its own finite lifecycle
    transitions (O(1) per changed entry, zero full-table rebuilds), and trim_locked releases
    records older than the retained frame window. Evicted entries or versions never borrow
    from future snapshots.
    """

    def __init__(
        self,
        *,
        max_versions_per_entry: int = DEFAULT_MAX_VERSIONS_PER_ENTRY,
        max_entries: int = DEFAULT_MAX_RETAINED_ENTRIES,
    ):
        if (isinstance(max_versions_per_entry, bool)
                or not isinstance(max_versions_per_entry, int)
                or max_versions_per_entry <= 0):
            raise ValueError(
                f'max_versions_per_entry must be a positive int, got {max_versions_per_entry!r}.'
            )
        if isinstance(max_entries, bool) or not isinstance(max_entries, int) or max_entries <= 0:
            raise ValueError(f'max_entries must be a positive int, got {max_entries!r}.')
        self.max_versions_per_entry = max_versions_per_entry
        self.max_entries = max_entries
        self._records: deque[_EntryRecord] = deque()
        self._by_id: dict[int, _EntryRecord] = {}
        self._min_frame: int | None = None
        self._frame_sorted = True
        self._evicted = False

    def __len__(self) -> int:
        return len(self._records)

    def clear(self) -> None:
        self._records.clear()
        self._by_id.clear()
        self._min_frame = None
        self._frame_sorted = True
        self._evicted = False

    def record_locked(self, exec_ms: int, entry: dict) -> bool:
        """Incrementally record one entry's immutable version at exact exec_ms (O(1))."""
        if exec_ms < 0:
            return False
        frame = entry['frame']
        if self._min_frame is not None and frame < self._min_frame:
            return False
        entry_id = id(entry)
        rec = self._by_id.get(entry_id)
        if rec is not None and rec.entry is entry:
            if rec.versions and exec_ms < rec.versions[-1][0]:
                return False
            if rec.versions and rec.versions[-1][1] == entry:
                return False
            frozen = copy_journal_entry(entry)
            if rec.versions and rec.versions[-1][0] == exec_ms:
                rec.versions[-1] = (exec_ms, frozen)
            else:
                if len(rec.versions) == self.max_versions_per_entry:
                    self._evicted = True
                rec.versions.append((exec_ms, frozen))
            return True

        while len(self._records) >= self.max_entries:
            evicted = self._records.popleft()
            if self._by_id.get(evicted.entry_id) is evicted:
                del self._by_id[evicted.entry_id]
            self._evicted = True

        versions: deque[tuple[int, dict]] = deque(maxlen=self.max_versions_per_entry)
        versions.append((exec_ms, copy_journal_entry(entry)))
        rec = _EntryRecord(entry_id=entry_id, entry=entry, frame=frame, versions=versions)
        if self._records and frame < self._records[-1].frame:
            self._frame_sorted = False
        self._records.append(rec)
        self._by_id[entry_id] = rec
        return True

    def trim_locked(self, first_frame: int) -> int:
        """Release all timeline records strictly older than `first_frame`."""
        if self._min_frame is None or first_frame > self._min_frame:
            self._min_frame = first_frame
        removed = 0
        if self._frame_sorted:
            while self._records and self._records[0].frame < first_frame:
                rec = self._records.popleft()
                if self._by_id.get(rec.entry_id) is rec:
                    del self._by_id[rec.entry_id]
                removed += 1
        else:
            kept: deque[_EntryRecord] = deque()
            sorted_ok = True
            for rec in self._records:
                if rec.frame < first_frame:
                    if self._by_id.get(rec.entry_id) is rec:
                        del self._by_id[rec.entry_id]
                    removed += 1
                else:
                    if kept and rec.frame < kept[-1].frame:
                        sorted_ok = False
                    kept.append(rec)
            self._records = kept
            self._frame_sorted = sorted_ok
        if removed:
            self._evicted = True
        return removed

    def select_locked(self, first_frame: int | None, last_frame: int | None, *, through_ms: int) -> list[dict]:
        """Collect latest immutable frozen version (recorded_ms <= through_ms) per matching retained entry."""
        matched: list[dict] = []
        frame_sorted = self._frame_sorted
        for rec in self._records:
            frame = rec.frame
            if last_frame is not None and frame > last_frame:
                if frame_sorted:
                    break
                continue
            if first_frame is not None and frame < first_frame:
                continue
            chosen = None
            for recorded_ms, frozen in reversed(rec.versions):
                if recorded_ms <= through_ms:
                    chosen = frozen
                    break
            if chosen is not None:
                matched.append(chosen)
        return matched


def materialize_opportunities(entries: Sequence[dict]) -> tuple[dict, ...]:
    """Return isolated caller-owned deep copies outside any journal lock."""
    return tuple(copy_journal_entry(entry) for entry in entries)
