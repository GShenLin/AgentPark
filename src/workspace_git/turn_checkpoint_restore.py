"""Conflict detection, symlink/TOCTOU guards, and safe blob restore for turn checkpoints."""
from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import os
from pathlib import Path
import secrets
import stat
from typing import Any, Literal

from .shadow_snapshot import ShadowGitSnapshotStore, ShadowSnapshotError

ChangeType = Literal["added", "modified", "deleted"]


@dataclass(frozen=True)
class CheckpointDiffEntry:
    path: str
    change_type: ChangeType
    conflict: bool = False
    conflict_reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "change_type": self.change_type,
            "conflict": self.conflict,
            "conflict_reason": self.conflict_reason,
        }


@dataclass(frozen=True)
class CheckpointConflict:
    path: str
    change_type: ChangeType
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {"path": self.path, "change_type": self.change_type, "reason": self.reason}


@dataclass(frozen=True)
class CheckpointPreviewResult:
    checkpoint_id: str
    trace_id: str
    entries: tuple[CheckpointDiffEntry, ...]
    conflicts: tuple[CheckpointConflict, ...]

    @property
    def has_conflicts(self) -> bool:
        return bool(self.conflicts)

    def to_dict(self) -> dict[str, Any]:
        return {
            "checkpoint_id": self.checkpoint_id,
            "trace_id": self.trace_id,
            "has_conflicts": self.has_conflicts,
            "entries": [entry.to_dict() for entry in self.entries],
            "conflicts": [item.to_dict() for item in self.conflicts],
        }


@dataclass(frozen=True)
class CheckpointRestoreResult:
    restored: list[str]
    conflicts: list[CheckpointConflict]
    skipped: list[str]
    deleted: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "restored": list(self.restored),
            "deleted": list(self.deleted),
            "conflicts": [item.to_dict() for item in self.conflicts],
            "skipped": list(self.skipped),
        }


@dataclass(frozen=True)
class RawTreeDiff:
    path: str
    change_type: ChangeType
    before_mode: str
    after_mode: str
    before_oid: str
    after_oid: str


@dataclass(frozen=True)
class DiskInspection:
    exists: bool
    identity: tuple[int, int] | None = None
    content: bytes | None = None
    mode: int | None = None
    error_reason: str = ""


def _is_link_or_junction(st: os.stat_result) -> bool:
    if stat.S_ISLNK(st.st_mode):
        return True
    mount_tag = getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", None)
    return mount_tag is not None and getattr(st, "st_reparse_tag", 0) == mount_tag


def validate_rel_parts(rel: str) -> tuple[str, ...] | None:
    if not rel or "\x00" in rel or "\\" in rel or rel.startswith("/"):
        return None
    parts = tuple(rel.split("/"))
    if any(not p or p in {".", ".."} for p in parts):
        return None
    if parts[0].lower() == ".git":
        return None
    return parts


def normalize_filter_path(raw: str, worktree: Path) -> str | None:
    text = str(raw or "").strip()
    if not text:
        return None
    candidate = Path(text)
    if candidate.is_absolute():
        try:
            text = candidate.resolve(strict=False).relative_to(worktree).as_posix()
        except ValueError:
            return None
    clean = text.replace("\\", "/")
    while clean.startswith("./"):
        clean = clean[2:]
    return clean if validate_rel_parts(clean) is not None else None


def _git_blob_oid(content: bytes, *, oid_len: int) -> str:
    header = f"blob {len(content)}\0".encode("ascii")
    hasher = hashlib.sha256() if oid_len == 64 else hashlib.sha1()
    hasher.update(header)
    hasher.update(content)
    return hasher.hexdigest()


def diff_tree_entries(store: ShadowGitSnapshotStore, before_tree: str, after_tree: str) -> list[RawTreeDiff]:
    proc = store.run_git(["diff-tree", "-r", "--no-renames", "--raw", "-z", before_tree, after_tree])
    if proc.returncode != 0:
        raise ShadowSnapshotError(f"git diff-tree failed: {proc.stderr.decode('utf-8', errors='replace')}")
    tokens = proc.stdout.split(b"\x00")
    entries: list[RawTreeDiff] = []
    idx = 0
    while idx + 1 < len(tokens):
        meta = tokens[idx].decode("ascii", errors="replace").strip()
        rel = tokens[idx + 1].decode("utf-8", errors="replace")
        idx += 2
        if not meta or not rel:
            continue
        fields = meta.lstrip(":").split()
        if len(fields) < 5:
            continue
        old_mode, new_mode, old_oid, new_oid, status = fields[:5]
        code = status[:1]
        change_type: ChangeType = "added" if code == "A" else "deleted" if code == "D" else "modified"
        entries.append(RawTreeDiff(rel, change_type, old_mode, new_mode, old_oid, new_oid))
    entries.sort(key=lambda item: item.path)
    return entries


def inspect_disk_path(worktree: Path, rel: str) -> DiskInspection:
    parts = validate_rel_parts(rel)
    if parts is None:
        return DiskInspection(exists=False, error_reason="invalid_path")
    current = worktree
    for component in parts[:-1]:
        current = current / component
        try:
            st = os.lstat(current)
        except FileNotFoundError:
            return DiskInspection(exists=False)
        if _is_link_or_junction(st):
            return DiskInspection(exists=True, error_reason="symlink_path")
        if not stat.S_ISDIR(st.st_mode):
            return DiskInspection(exists=True, error_reason="non_directory_parent")
    target = current / parts[-1]
    try:
        st = os.lstat(target)
    except FileNotFoundError:
        return DiskInspection(exists=False)
    if _is_link_or_junction(st):
        return DiskInspection(exists=True, error_reason="symlink_path")
    if stat.S_ISDIR(st.st_mode):
        return DiskInspection(exists=True, error_reason="unexpected_directory")
    if not stat.S_ISREG(st.st_mode):
        return DiskInspection(exists=True, error_reason="unsupported_file_type")
    try:
        target.resolve(strict=False).relative_to(worktree)
    except ValueError:
        return DiskInspection(exists=True, error_reason="symlink_path")

    identity = (st.st_dev, st.st_ino)
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(target, flags)
    except OSError:
        return DiskInspection(exists=True, error_reason="symlink_path")
    try:
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode) or (fst.st_dev, fst.st_ino) != identity:
            return DiskInspection(exists=True, error_reason="toctou_mismatch")
        with os.fdopen(fd, "rb", closefd=False) as handle:
            data = handle.read()
    finally:
        os.close(fd)
    return DiskInspection(exists=True, identity=identity, content=data, mode=stat.S_IMODE(st.st_mode))


def evaluate_diff_entry(worktree: Path, diff: RawTreeDiff) -> tuple[CheckpointDiffEntry, DiskInspection]:
    if diff.before_mode == "120000" or diff.after_mode == "120000":
        return CheckpointDiffEntry(diff.path, diff.change_type, True, "symlink_path"), DiskInspection(False, error_reason="symlink_path")
    insp = inspect_disk_path(worktree, diff.path)
    if insp.error_reason:
        return CheckpointDiffEntry(diff.path, diff.change_type, True, insp.error_reason), insp
    if diff.change_type == "deleted":
        if insp.exists:
            return CheckpointDiffEntry(diff.path, diff.change_type, True, "modified_after_turn"), insp
        return CheckpointDiffEntry(diff.path, diff.change_type, False, ""), insp
    if not insp.exists or insp.content is None:
        return CheckpointDiffEntry(diff.path, diff.change_type, True, "modified_after_turn"), insp
    if _git_blob_oid(insp.content, oid_len=len(diff.after_oid)) != diff.after_oid:
        return CheckpointDiffEntry(diff.path, diff.change_type, True, "modified_after_turn"), insp
    return CheckpointDiffEntry(diff.path, diff.change_type, False, ""), insp


def _ensure_safe_parent_dirs(worktree: Path, parts: tuple[str, ...]) -> tuple[Path | None, str]:
    current = worktree
    for component in parts[:-1]:
        current = current / component
        try:
            st = os.lstat(current)
        except FileNotFoundError:
            os.mkdir(current)
            continue
        if _is_link_or_junction(st):
            return None, "symlink_path"
        if not stat.S_ISDIR(st.st_mode):
            return None, "non_directory_parent"
    return current, ""


def _read_before_blob(store: ShadowGitSnapshotStore, oid: str) -> bytes:
    proc = store.run_git(["cat-file", "blob", oid])
    if proc.returncode != 0:
        raise ShadowSnapshotError(f"git cat-file failed for {oid}: {proc.stderr.decode('utf-8', errors='replace')}")
    return proc.stdout


def _verify_target_identity(target: Path, expected: tuple[int, int] | None) -> str:
    try:
        st = os.lstat(target)
    except FileNotFoundError:
        return "toctou_mismatch"
    if _is_link_or_junction(st):
        return "symlink_path"
    if not stat.S_ISREG(st.st_mode) or (st.st_dev, st.st_ino) != expected:
        return "toctou_mismatch"
    return ""


def restore_entry_checked(store: ShadowGitSnapshotStore, worktree: Path, diff: RawTreeDiff, insp: DiskInspection) -> str:
    parts = validate_rel_parts(diff.path)
    if parts is None:
        return "invalid_path"
    parent_dir, parent_err = _ensure_safe_parent_dirs(worktree, parts)
    if parent_err or parent_dir is None:
        return parent_err or "invalid_path"
    target = parent_dir / parts[-1]
    if diff.change_type == "added":
        err = _verify_target_identity(target, insp.identity)
        if err:
            return err
        os.unlink(target)
        return ""

    blob = _read_before_blob(store, diff.before_oid)
    file_mode = 0o755 if diff.before_mode == "100755" else 0o644
    if diff.change_type == "deleted":
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(target, flags, file_mode)
        except FileExistsError:
            return "toctou_mismatch"
        try:
            with os.fdopen(fd, "wb", closefd=False) as handle:
                handle.write(blob)
        finally:
            os.close(fd)
        return ""

    tmp_path = parent_dir / f".{parts[-1]}.ap-restore-{secrets.token_hex(6)}"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    fd = os.open(tmp_path, flags, file_mode)
    try:
        try:
            with os.fdopen(fd, "wb", closefd=False) as handle:
                handle.write(blob)
        finally:
            os.close(fd)
        if os.name != "nt" and insp.mode is not None and diff.before_mode == diff.after_mode:
            os.chmod(tmp_path, insp.mode)
        err = _verify_target_identity(target, insp.identity)
        if err:
            return err
        os.replace(tmp_path, target)
        return ""
    finally:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)


__all__ = [
    "ChangeType",
    "CheckpointConflict",
    "CheckpointDiffEntry",
    "CheckpointPreviewResult",
    "CheckpointRestoreResult",
    "DiskInspection",
    "RawTreeDiff",
    "diff_tree_entries",
    "evaluate_diff_entry",
    "inspect_disk_path",
    "normalize_filter_path",
    "restore_entry_checked",
    "validate_rel_parts",
]
