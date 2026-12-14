"""Bounded, process-local ID index for archived JSONL under the memory lock."""
from __future__ import annotations

import os
from collections import OrderedDict
from dataclasses import dataclass
from threading import Lock

from .node_memory_records import read_record_ids


@dataclass(frozen=True)
class ArchiveRevision:
    device: int
    inode: int
    size: int
    mtime_ns: int
    ctime_ns: int


def _revision(path: str) -> ArchiveRevision | None:
    try:
        stat = os.stat(path)
    except FileNotFoundError:
        return None
    return ArchiveRevision(stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)


class ArchiveIdIndex:
    """The JSONL file is authoritative; readers and writers share its transaction."""

    def __init__(self, max_files: int = 32) -> None:
        self._max_files = max_files
        self._files: OrderedDict[str, tuple[ArchiveRevision, frozenset[str]]] = OrderedDict()
        self._lock = Lock()

    def read(self, path: str) -> frozenset[str]:
        path = os.path.normcase(os.path.abspath(path))
        revision = _revision(path)
        with self._lock:
            entry = self._files.get(path)
            if entry is not None and entry[0] == revision:
                self._files.move_to_end(path)
                return entry[1]
        if revision is None:
            return frozenset()
        ids = frozenset(read_record_ids(path))
        self.remember(path, ids)
        return ids

    def remember(self, path: str, ids: frozenset[str]) -> None:
        """Publish the IDs only after the caller has successfully appended the JSONL."""
        path = os.path.normcase(os.path.abspath(path))
        revision = _revision(path)
        if revision is None:
            return
        with self._lock:
            self._files[path] = revision, ids
            self._files.move_to_end(path)
            if len(self._files) > self._max_files:
                self._files.popitem(last=False)
