"""Workspace file-change detection for WorkPersisted runtime events."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import os
from typing import Any

from src.remote_workspace.routing import remote_workspace_enabled

from .workspace_change_git import GitStatusRecord, capture_git_state, diff_git_states


MAX_SCAN_FILES = 20_000
MAX_HASH_FILE_SIZE = 512 * 1024
MAX_HASH_TOTAL_BYTES = 16 * 1024 * 1024
DEFAULT_MAX_REPORTED_FILES = 50

NON_GIT_IGNORED_DIRS = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        "node_modules",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        ".venv",
        "venv",
        ".tox",
        ".nox",
        ".next",
        ".nuxt",
        "dist",
        "build",
        "target",
        ".gradle",
        ".idea",
        ".vscode",
        ".cache",
        ".runtime",
    }
)

NON_GIT_IGNORED_FILENAMES = frozenset({".DS_Store", "Thumbs.db"})
NON_GIT_IGNORED_SUFFIXES = (".pyc", ".pyo", ".swp", ".swo", ".tmp")


@dataclass(frozen=True)
class FileFingerprint:
    exists: bool
    size: int = 0
    mtime_ns: int = 0
    sha256: str = ""

    def matches(self, other: FileFingerprint) -> bool:
        if self.exists != other.exists or self.size != other.size:
            return False
        if self.sha256 and other.sha256:
            return self.sha256 == other.sha256
        return self.mtime_ns == other.mtime_ns


@dataclass(frozen=True)
class FileChangeEntry:
    status: str
    path: str


@dataclass(frozen=True)
class WorkspaceSnapshot:
    working_path: str
    mode: str  # "git" | "scan"
    repo_root: str = ""
    head_oid: str | None = None
    git_entries: dict[str, GitStatusRecord] | None = None
    scan_entries: dict[str, FileFingerprint] | None = None
    truncated: bool = False


@dataclass(frozen=True)
class WorkspaceChangeSummary:
    working_path: str
    mode: str
    changes: tuple[FileChangeEntry, ...] = ()
    truncated: bool = False

    @property
    def has_changes(self) -> bool:
        return bool(self.changes)

    def to_payload_fields(self, *, max_items: int = DEFAULT_MAX_REPORTED_FILES) -> dict[str, Any]:
        entries = self.changes[:max_items]
        return {
            "working_path": self.working_path,
            "has_file_changes": self.has_changes,
            "changed_files_count": len(self.changes),
            "changed_files": [f"{item.status} {item.path}" for item in entries],
            "changed_files_truncated": len(self.changes) > max_items or self.truncated,
        }


def resolve_local_working_path(context: dict[str, Any], cfg: dict[str, Any]) -> str:
    remote_flag = context.get("remote_enabled")
    if remote_flag is None:
        remote_flag = cfg.get("remote_enabled", False)
    if remote_workspace_enabled(remote_flag):
        return ""
    raw = str(context.get("working_path") or cfg.get("working_path") or "").strip()
    if not raw:
        return ""
    resolved = os.path.abspath(os.path.expanduser(raw))
    if not os.path.isdir(resolved):
        return ""
    return resolved


def capture_workspace_snapshot(working_path: str) -> WorkspaceSnapshot | None:
    safe_path = str(working_path or "").strip()
    if not safe_path:
        return None
    resolved = os.path.abspath(os.path.expanduser(safe_path))
    if not os.path.isdir(resolved):
        return None
    git_state = capture_git_state(
        resolved,
        fingerprint_path=_fingerprint_path,
        max_hash_total_bytes=MAX_HASH_TOTAL_BYTES,
        normalize_rel_path=_normalize_rel_path,
    )
    if git_state is not None:
        repo_root, head_oid, entries = git_state
        return WorkspaceSnapshot(
            working_path=resolved,
            mode="git",
            repo_root=repo_root,
            head_oid=head_oid,
            git_entries=entries,
        )
    return _capture_scan_snapshot(resolved)


def diff_workspace_snapshot(before: WorkspaceSnapshot) -> WorkspaceChangeSummary:
    if before.mode == "git":
        after_state = capture_git_state(
            before.working_path,
            fingerprint_path=_fingerprint_path,
            max_hash_total_bytes=MAX_HASH_TOTAL_BYTES,
            normalize_rel_path=_normalize_rel_path,
        )
        if after_state is not None and after_state[0] == before.repo_root:
            _, after_head_oid, after_entries = after_state
            raw_changes = diff_git_states(
                working_path=before.working_path,
                repo_root=before.repo_root,
                before_head_oid=before.head_oid,
                after_head_oid=after_head_oid,
                before_entries=before.git_entries or {},
                after_entries=after_entries,
                normalize_rel_path=_normalize_rel_path,
            )
            return WorkspaceChangeSummary(
                working_path=before.working_path,
                mode="git",
                changes=tuple(FileChangeEntry(status=status, path=path) for status, path in raw_changes),
            )
        return WorkspaceChangeSummary(working_path=before.working_path, mode=before.mode)
    after = _capture_scan_snapshot(before.working_path)
    return _diff_scan_snapshots(before, after)


def format_changed_files_lines(payload: dict[str, Any]) -> list[str]:
    changed_files = payload.get("changed_files")
    if not isinstance(changed_files, list):
        return []
    entries = [str(item).strip() for item in changed_files if str(item or "").strip()]
    if not entries:
        return []
    lines: list[str] = []
    working_path = str(payload.get("working_path") or "").strip()
    if working_path:
        lines.append(f"working_path: {working_path}")
    total = payload.get("changed_files_count")
    count = total if isinstance(total, int) and total >= len(entries) else len(entries)
    header = (
        f"changed_files ({count}, truncated):"
        if payload.get("changed_files_truncated")
        else f"changed_files ({count}):"
    )
    lines.append(header)
    for entry in entries:
        lines.append(f"- {entry}")
    return lines


def _capture_scan_snapshot(working_path: str) -> WorkspaceSnapshot:
    entries: dict[str, FileFingerprint] = {}
    hash_budget = [MAX_HASH_TOTAL_BYTES]
    truncated = False
    stack = [working_path]
    while stack:
        current_dir = stack.pop()
        try:
            with os.scandir(current_dir) as it:
                for entry in it:
                    name = entry.name
                    if entry.is_dir(follow_symlinks=False):
                        if name not in NON_GIT_IGNORED_DIRS:
                            stack.append(entry.path)
                        continue
                    if not entry.is_file(follow_symlinks=False):
                        continue
                    if name in NON_GIT_IGNORED_FILENAMES or name.endswith(NON_GIT_IGNORED_SUFFIXES):
                        continue
                    if len(entries) >= MAX_SCAN_FILES:
                        truncated = True
                        break
                    rel = _normalize_rel_path(os.path.relpath(entry.path, working_path))
                    entries[rel] = _fingerprint_entry(entry, hash_budget)
        except OSError:
            continue
        if truncated:
            break
    return WorkspaceSnapshot(
        working_path=working_path,
        mode="scan",
        scan_entries=entries,
        truncated=truncated,
    )


def _diff_scan_snapshots(before: WorkspaceSnapshot, after: WorkspaceSnapshot) -> WorkspaceChangeSummary:
    before_entries = before.scan_entries or {}
    after_entries = after.scan_entries or {}
    entries: list[FileChangeEntry] = []
    for path, after_fp in after_entries.items():
        before_fp = before_entries.get(path)
        if before_fp is None:
            entries.append(FileChangeEntry(status="A", path=path))
        elif not before_fp.matches(after_fp):
            entries.append(FileChangeEntry(status="M", path=path))
    for path in before_entries:
        if path not in after_entries:
            entries.append(FileChangeEntry(status="D", path=path))
    entries.sort(key=lambda item: item.path)
    return WorkspaceChangeSummary(
        working_path=before.working_path,
        mode="scan",
        changes=tuple(entries),
        truncated=before.truncated or after.truncated,
    )


def _fingerprint_entry(entry: os.DirEntry[str], hash_budget: list[int]) -> FileFingerprint:
    try:
        st = entry.stat(follow_symlinks=False)
    except OSError:
        return FileFingerprint(exists=False)
    return _fingerprint_stat(entry.path, st, hash_budget)


def _fingerprint_path(path: str, hash_budget: list[int]) -> FileFingerprint:
    try:
        st = os.lstat(path)
    except OSError:
        return FileFingerprint(exists=False)
    return _fingerprint_stat(path, st, hash_budget)


def _fingerprint_stat(path: str, st: os.stat_result, hash_budget: list[int]) -> FileFingerprint:
    size = int(st.st_size)
    mtime_ns = int(st.st_mtime_ns)
    digest = ""
    if size <= MAX_HASH_FILE_SIZE and hash_budget[0] >= size:
        try:
            with open(path, "rb") as handle:
                data = handle.read(MAX_HASH_FILE_SIZE + 1)
            if len(data) <= MAX_HASH_FILE_SIZE:
                digest = hashlib.sha256(data).hexdigest()
                hash_budget[0] -= len(data)
        except OSError:
            return FileFingerprint(exists=False)
    return FileFingerprint(exists=True, size=size, mtime_ns=mtime_ns, sha256=digest)


def _normalize_rel_path(path: str) -> str:
    normalized = path.replace("\\", "/")
    while normalized.startswith("./"):
        normalized = normalized[2:]
    return normalized
