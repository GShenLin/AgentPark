"""Bounded, shared, asynchronously refreshed directory snapshots for @ mentions."""
from collections import OrderedDict
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
import logging
import os
from pathlib import Path
import stat
import threading
import time

from src.workspace_file_search import FileIndex, FileSearchQuery, FileSearchResult, file_choices

logger = logging.getLogger(__name__)


# Explicit discovery policy: generated/dependency trees and links are excluded.
EXCLUDED_DIRECTORIES = frozenset({
    ".git", ".svn", ".hg", "node_modules", ".venv", "venv", "__pycache__",
    ".pytest_cache", ".mypy_cache", ".ruff_cache", ".tox", "dist", "build",
    "coverage", "Binaries", "Intermediate", "DerivedDataCache",
})
MAX_FILES = 100_000
MAX_DIRECTORIES = 20_000


@dataclass(frozen=True)
class DirectorySnapshot:
    modified: int
    files: tuple[str, ...]
    directories: tuple[str, ...]
    truncated: bool = False


@dataclass
class RootIndex:
    index: FileIndex | None = None
    directories: dict[str, DirectorySnapshot] = field(default_factory=dict)
    future: Future | None = None
    checked_at: float = 0
    error: str | None = None


def scan(root: Path, previous: dict[str, DirectorySnapshot]) -> tuple[dict[str, DirectorySnapshot], list[str], bool]:
    snapshots: dict[str, DirectorySnapshot] = {}
    paths: list[str] = []
    pending = [""]
    truncated = False
    while pending:
        relative = pending.pop()
        directory = root / relative
        # Do not follow symlinks/junctions, including ones introduced after a prior scan.
        info = directory.lstat()
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_reparse_tag", 0) == getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", None):
            continue
        modified = info.st_mtime_ns
        snapshot = previous.get(relative)
        if snapshot is None or snapshot.modified != modified:
            files, children = [], []
            directory_truncated = False
            with os.scandir(directory) as entries:
                for entry in entries:
                    if entry.is_symlink():
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        if entry.name not in EXCLUDED_DIRECTORIES:
                            children.append(entry.name)
                    elif entry.is_file(follow_symlinks=False):
                        files.append(entry.name)
                    if len(files) >= MAX_FILES or len(children) >= MAX_DIRECTORIES:
                        directory_truncated = True
                        break
            snapshot = DirectorySnapshot(modified, tuple(sorted(files)), tuple(sorted(children)), directory_truncated)
        truncated |= snapshot.truncated
        snapshots[relative] = snapshot
        remaining = MAX_FILES - len(paths)
        paths.extend(f"{relative}/{name}" if relative else name for name in snapshot.files[:remaining])
        children = [f"{relative}/{name}" if relative else name for name in snapshot.directories]
        available = MAX_DIRECTORIES - len(snapshots) - len(pending)
        pending.extend(reversed(children[:max(0, available)]))
        truncated |= len(children) > available or len(snapshot.files) > remaining
        if len(paths) >= MAX_FILES:
            truncated |= bool(pending)
            break
    return snapshots, paths, truncated


class WorkspaceFileIndexes:
    def __init__(self, *, capacity: int = 4, refresh_seconds: float = 3):
        self.capacity = capacity
        self.refresh_seconds = refresh_seconds
        self._lock = threading.Lock()
        self._roots: OrderedDict[Path, RootIndex] = OrderedDict()
        self._executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="file-mentions")

    def search(self, root: Path, query: FileSearchQuery) -> FileSearchResult:
        root = root.resolve(strict=True)
        if not root.is_dir():
            raise ValueError(f"Working path is not a directory: {root}")
        with self._lock:
            state = self._roots.get(root)
            if state is None:
                if len(self._roots) >= self.capacity:
                    # Never evict an in-progress build and duplicate its work.
                    idle = next((key for key, value in self._roots.items() if value.future is None), None)
                    if idle is None:
                        raise RuntimeError("File indexes are busy; retry after indexing finishes.")
                    del self._roots[idle]
                state = RootIndex()
                self._roots[root] = state
            self._roots.move_to_end(root)
            if state.future is None and time.monotonic() - state.checked_at >= self.refresh_seconds:
                state.future = self._executor.submit(self._refresh, root, state)
            index, error, indexing = state.index, state.error, state.future is not None
        return FileSearchResult(
            root=str(root), files=file_choices(root, index.search(query.query, query.limit)) if index else [],
            indexing=indexing, truncated=index.truncated if index else False,
            indexed_count=len(index.paths) if index else 0, error=error,
        )

    def _refresh(self, root: Path, state: RootIndex) -> None:
        try:
            directories, paths, truncated = scan(root, state.directories)
            index = state.index
            if directories != state.directories or index is None or index.truncated != truncated:
                index = FileIndex.build(paths, truncated=truncated)
            with self._lock:
                state.index, state.directories, state.error = index, directories, None
        except Exception as exc:
            logger.exception("Could not refresh workspace file index: %s", root)
            with self._lock:
                state.error = f"{type(exc).__name__}: {exc}"
        finally:
            with self._lock:
                state.checked_at, state.future = time.monotonic(), None

    def close(self) -> None:
        self._executor.shutdown(wait=True, cancel_futures=True)


workspace_file_indexes = WorkspaceFileIndexes()
