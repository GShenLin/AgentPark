"""Per-agent Workspace Read-Before-Write SHA-256 hash guard for existing files."""
from __future__ import annotations

import hashlib
import os
import threading

MAX_HASH_BYTES = 16 * 1024 * 1024  # 16 MiB streaming cap


def _canonical_path(path: str) -> str:
    return os.path.normcase(os.path.realpath(os.path.abspath(path)))


def compute_file_sha256(file_path: str) -> str | None:
    """Compute streaming SHA-256 of an existing file (returns None if missing or > MAX_HASH_BYTES)."""
    try:
        st = os.stat(file_path)
    except OSError:
        return None
    if st.st_size > MAX_HASH_BYTES:
        return f"oversized:{st.st_size}:{st.st_mtime_ns}"
    h = hashlib.sha256()
    try:
        with open(file_path, "rb") as fh:
            while True:
                chunk = fh.read(65536)
                if not chunk:
                    break
                h.update(chunk)
    except OSError:
        return None
    return h.hexdigest()


class WorkspaceReadMarks:
    """Thread-safe map of canonical file paths read by this agent to their last-observed SHA-256."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._marks: dict[str, str] = {}

    def record(self, file_path: str, digest: str | None = None) -> str | None:
        key = _canonical_path(file_path)
        sha = digest if digest is not None else compute_file_sha256(file_path)
        if sha is None:
            return None
        with self._lock:
            self._marks[key] = sha
            if len(self._marks) > 512:
                oldest = next(iter(self._marks))
                self._marks.pop(oldest, None)
        return sha

    def get(self, file_path: str) -> str | None:
        key = _canonical_path(file_path)
        with self._lock:
            return self._marks.get(key)

    def invalidate(self, file_path: str) -> None:
        key = _canonical_path(file_path)
        with self._lock:
            self._marks.pop(key, None)


def _marks_for_agent(agent: object) -> WorkspaceReadMarks | None:
    if agent is None:
        return None
    marks = getattr(agent, "_agentpark_read_marks", None)
    if not isinstance(marks, WorkspaceReadMarks):
        marks = WorkspaceReadMarks()
        try:
            setattr(agent, "_agentpark_read_marks", marks)
        except Exception:
            return None
    return marks


def record_file_read(agent: object, file_path: str) -> str | None:
    marks = _marks_for_agent(agent)
    if marks is None:
        return None
    return marks.record(file_path)


def record_file_written(agent: object, file_path: str) -> str | None:
    marks = _marks_for_agent(agent)
    if marks is None:
        return None
    return marks.record(file_path)


def verify_read_before_write(agent: object, file_path: str) -> tuple[bool, str]:
    """Ensure an agent has read the current on-disk content of an existing file before overwriting/appending."""
    marks = _marks_for_agent(agent)
    if marks is None:
        return True, ""
    if not os.path.exists(file_path):
        return True, ""
    current_hash = compute_file_sha256(file_path)
    if current_hash is None:
        return True, ""
    seen_hash = marks.get(file_path)
    if seen_hash is None:
        return (
            False,
            f"Read-before-write blocked: existing file {file_path!r} must be inspected with read_file "
            "before calling write_file to prevent blind overwrites or duplicate appends.",
        )
    if seen_hash != current_hash:
        return (
            False,
            f"Read-before-write blocked: {file_path!r} changed on disk since your last read_file "
            "(stale content hash). Call read_file again before writing.",
        )
    return True, ""


__all__ = [
    "WorkspaceReadMarks",
    "compute_file_sha256",
    "record_file_read",
    "record_file_written",
    "verify_read_before_write",
]
