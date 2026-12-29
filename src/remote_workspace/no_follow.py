"""Workspace path confinement and symlink/TOCTOU protection for remote file access."""
from __future__ import annotations

import errno
import ntpath
import os
import posixpath
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO


_IO_REPARSE_TAG_MOUNT_POINT = getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", 0xA0000003)
_IO_REPARSE_TAG_SYMLINK = getattr(stat, "IO_REPARSE_TAG_SYMLINK", 0xA000000C)
_FILE_ATTRIBUTE_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
_LINK_REPARSE_TAGS = frozenset({_IO_REPARSE_TAG_MOUNT_POINT, _IO_REPARSE_TAG_SYMLINK})


class PathConfinementError(PermissionError):
    """Raised when a requested path violates workspace boundary or symlink policy."""


class SymlinkDisallowedError(PathConfinementError):
    """Raised when a symlink, junction, or link reparse point is encountered with follow_symlinks=False."""


class PathEscapeError(PathConfinementError):
    """Raised when a path escapes outside the bound workspace root."""


class NotRegularFileError(PathConfinementError):
    """Raised when an operation requires a regular file but encounters another filesystem object."""


@dataclass(frozen=True)
class ResolvedPathInfo:
    root: Path
    resolved_path: Path
    relative_path: str
    st_dev: int | None
    st_ino: int | None
    st_mode: int | None
    size_bytes: int | None
    mtime_ns: int | None
    exists: bool
    is_file: bool
    is_dir: bool
    follow_symlinks: bool
    followed_symlink: bool = False


def is_symlink_or_reparse_point(path: str | Path, st: os.stat_result | None = None) -> bool:
    """Return True if *path* is a symlink, Windows junction, or link reparse point."""
    target = os.fspath(path)
    if st is None:
        try:
            st = os.lstat(target)
        except OSError:
            return False
    if stat.S_ISLNK(st.st_mode):
        return True
    isjunction = getattr(os.path, "isjunction", None)
    if callable(isjunction):
        try:
            if isjunction(target):
                return True
        except OSError:
            pass
    reparse_tag = getattr(st, "st_reparse_tag", 0)
    if reparse_tag in _LINK_REPARSE_TAGS:
        return True
    file_attrs = getattr(st, "st_file_attributes", 0)
    if (file_attrs & _FILE_ATTRIBUTE_REPARSE_POINT) and reparse_tag == 0:
        return True
    return False


def _validate_root(root: str | Path) -> tuple[Path, Path]:
    raw = os.fspath(root)
    if not isinstance(raw, str) or not raw.strip() or "\x00" in raw:
        raise PathConfinementError("Workspace root must be a non-empty valid path.")
    abs_root = Path(os.path.abspath(raw))
    if not abs_root.exists() or not abs_root.is_dir():
        raise PathConfinementError(f"Workspace root is not an existing directory: {root}")
    real_root = Path(os.path.realpath(abs_root))
    if not real_root.is_dir():
        raise PathConfinementError(f"Resolved workspace root is not a directory: {real_root}")
    return abs_root, real_root


def _normalize_component(part: str) -> str:
    return part.casefold() if os.name == "nt" else part


def _split_raw_parts(path_str: str) -> list[str]:
    if os.name == "nt":
        return [p for p in path_str.replace("\\", "/").split("/") if p]
    return [p for p in path_str.split("/") if p]


def _extract_relative_parts(abs_root: Path, real_root: Path, target_str: str) -> list[str]:
    if "\x00" in target_str:
        raise PathEscapeError("Target path must not contain null bytes.")
    if target_str.startswith("\\\\?\\") or target_str.startswith("\\\\.\\"):
        raise PathEscapeError(f"Device namespace paths are disallowed: {target_str}")
    if ntpath.isabs(target_str) or posixpath.isabs(target_str):
        if os.name == "nt":
            target_drive, target_rest = ntpath.splitdrive(target_str)
            for candidate_root in (real_root, abs_root):
                root_drive, root_rest = ntpath.splitdrive(str(candidate_root))
                if target_drive.casefold() != root_drive.casefold():
                    continue
                root_parts = _split_raw_parts(root_rest)
                target_parts = _split_raw_parts(target_rest)
                if len(target_parts) >= len(root_parts) and [
                    _normalize_component(p) for p in target_parts[: len(root_parts)]
                ] == [_normalize_component(p) for p in root_parts]:
                    return target_parts[len(root_parts) :]
            raise PathEscapeError(f"Absolute path escapes workspace root: {target_str}")
        for candidate_root in (real_root, abs_root):
            root_parts = _split_raw_parts(str(candidate_root))
            target_parts = _split_raw_parts(target_str)
            if len(target_parts) >= len(root_parts) and target_parts[: len(root_parts)] == root_parts:
                return target_parts[len(root_parts) :]
        raise PathEscapeError(f"Absolute path escapes workspace root: {target_str}")
    if os.name == "nt" and ntpath.splitdrive(target_str)[0]:
        raise PathEscapeError(f"Drive-relative path is disallowed: {target_str}")
    return _split_raw_parts(target_str)


def _is_within_root(real_root: Path, candidate: Path) -> bool:
    try:
        common = os.path.commonpath([str(real_root), str(candidate)])
    except ValueError:
        return False
    return os.path.normcase(common) == os.path.normcase(str(real_root))


def _relative_posix(real_root: Path, candidate: Path) -> str:
    rel = os.path.relpath(str(candidate), str(real_root))
    if rel in (".", ""):
        return "."
    return rel.replace("\\", "/")


def resolve_confined_path(
    root: str | Path,
    target: str | Path,
    *,
    follow_symlinks: bool = False,
    must_exist: bool = True,
) -> ResolvedPathInfo:
    """Resolve *target* inside *root*, rejecting escapes and disallowed symlinks."""
    if not isinstance(follow_symlinks, bool):
        raise TypeError("follow_symlinks must be a boolean")
    abs_root, real_root = _validate_root(root)
    target_str = os.fspath(target)
    if not isinstance(target_str, str):
        raise TypeError("target must be a path string or PathLike")
    rel_parts = _extract_relative_parts(abs_root, real_root, target_str.strip())

    stack: list[str] = []
    current = real_root
    followed_symlink = False
    exists = True

    for part in rel_parts:
        if part in ("", "."):
            continue
        if part == "..":
            if not stack:
                raise PathEscapeError(f"Path escapes workspace root via '..': {target_str}")
            stack.pop()
            current = real_root.joinpath(*stack) if stack else real_root
            try:
                os.lstat(current)
                exists = True
            except FileNotFoundError:
                exists = False
            continue
        candidate = current / part
        if exists:
            try:
                st = os.lstat(candidate)
            except FileNotFoundError:
                if must_exist:
                    raise FileNotFoundError(f"Path does not exist inside workspace: {candidate}") from None
                exists = False
                stack.append(part)
                current = candidate
                continue
            if is_symlink_or_reparse_point(candidate, st):
                if not follow_symlinks:
                    raise SymlinkDisallowedError(f"Symlink or reparse point is disallowed: {candidate}")
                followed_symlink = True
                resolved_step = Path(os.path.realpath(candidate))
                if not _is_within_root(real_root, resolved_step):
                    raise PathEscapeError(f"Symlink target escapes workspace root: {candidate} -> {resolved_step}")
                if not resolved_step.exists():
                    if must_exist:
                        raise FileNotFoundError(f"Symlink target does not exist: {candidate}")
                    exists = False
                rel_step = _relative_posix(real_root, resolved_step)
                stack = [] if rel_step == "." else rel_step.split("/")
                current = resolved_step
                continue
        stack.append(part)
        current = candidate

    canonical = Path(os.path.realpath(current)) if exists else current
    if not _is_within_root(real_root, canonical):
        raise PathEscapeError(f"Resolved path escapes workspace root: {canonical}")

    final_st: os.stat_result | None = None
    if exists:
        try:
            final_st = os.stat(canonical) if follow_symlinks else os.lstat(canonical)
        except FileNotFoundError:
            if must_exist:
                raise FileNotFoundError(f"Path does not exist inside workspace: {canonical}") from None
            exists = False
        if final_st is not None and not follow_symlinks and is_symlink_or_reparse_point(canonical, final_st):
            raise SymlinkDisallowedError(f"Symlink or reparse point is disallowed: {canonical}")

    return ResolvedPathInfo(
        root=real_root,
        resolved_path=canonical,
        relative_path=_relative_posix(real_root, canonical),
        st_dev=final_st.st_dev if final_st is not None else None,
        st_ino=final_st.st_ino if final_st is not None else None,
        st_mode=final_st.st_mode if final_st is not None else None,
        size_bytes=final_st.st_size if final_st is not None else None,
        mtime_ns=final_st.st_mtime_ns if final_st is not None else None,
        exists=exists and final_st is not None,
        is_file=bool(final_st is not None and stat.S_ISREG(final_st.st_mode)),
        is_dir=bool(final_st is not None and stat.S_ISDIR(final_st.st_mode)),
        follow_symlinks=follow_symlinks,
        followed_symlink=followed_symlink,
    )


def open_confined_regular_file(
    root: str | Path,
    target: str | Path,
    *,
    follow_symlinks: bool = False,
) -> tuple[BinaryIO, ResolvedPathInfo]:
    """Open a regular file inside *root* using O_NOFOLLOW + fstat/lstat identity verification."""
    info = resolve_confined_path(root, target, follow_symlinks=follow_symlinks, must_exist=True)
    if not info.is_file:
        raise NotRegularFileError(f"Target path is not a regular file: {info.resolved_path}")

    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_CLOEXEC", 0)
    if not follow_symlinks and hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW

    fd: int
    if (
        not follow_symlinks
        and os.name != "nt"
        and hasattr(os, "O_NOFOLLOW")
        and hasattr(os, "O_DIRECTORY")
    ):
        dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
        parts = [p for p in info.relative_path.split("/") if p and p != "."]
        if not parts:
            raise NotRegularFileError(f"Target path is not a regular file: {info.resolved_path}")
        cur_fd = os.open(os.fspath(info.root), dir_flags)
        try:
            for dir_part in parts[:-1]:
                next_fd = os.open(dir_part, dir_flags, dir_fd=cur_fd)
                os.close(cur_fd)
                cur_fd = next_fd
            fd = os.open(parts[-1], flags, dir_fd=cur_fd)
        except OSError as exc:
            if exc.errno in {errno.ELOOP, getattr(errno, "EMLINK", -1)}:
                raise SymlinkDisallowedError(f"Refused to follow symlink on open: {info.resolved_path}") from exc
            raise
        finally:
            try:
                os.close(cur_fd)
            except OSError:
                pass
    else:
        try:
            fd = os.open(os.fspath(info.resolved_path), flags)
        except OSError as exc:
            if exc.errno in {errno.ELOOP, getattr(errno, "EMLINK", -1)}:
                raise SymlinkDisallowedError(f"Refused to follow symlink on open: {info.resolved_path}") from exc
            raise

    try:
        fd_stat = os.fstat(fd)
        if not stat.S_ISREG(fd_stat.st_mode):
            raise NotRegularFileError(f"Opened descriptor is not a regular file: {info.resolved_path}")
        if (fd_stat.st_dev, fd_stat.st_ino) != (info.st_dev, info.st_ino):
            raise SymlinkDisallowedError(
                f"File identity changed between lstat and open (possible TOCTOU swap): {info.resolved_path}"
            )
        if not follow_symlinks:
            post_lstat = os.lstat(info.resolved_path)
            if is_symlink_or_reparse_point(info.resolved_path, post_lstat):
                raise SymlinkDisallowedError(f"Path became a symlink during open: {info.resolved_path}")
            if (post_lstat.st_dev, post_lstat.st_ino) != (fd_stat.st_dev, fd_stat.st_ino):
                raise SymlinkDisallowedError(
                    f"File identity changed after open (possible TOCTOU swap): {info.resolved_path}"
                )
        stream = os.fdopen(fd, "rb")
    except BaseException:
        try:
            os.close(fd)
        except OSError:
            pass
        raise

    verified_info = ResolvedPathInfo(
        root=info.root,
        resolved_path=info.resolved_path,
        relative_path=info.relative_path,
        st_dev=fd_stat.st_dev,
        st_ino=fd_stat.st_ino,
        st_mode=fd_stat.st_mode,
        size_bytes=fd_stat.st_size,
        mtime_ns=fd_stat.st_mtime_ns,
        exists=True,
        is_file=True,
        is_dir=False,
        follow_symlinks=follow_symlinks,
        followed_symlink=info.followed_symlink,
    )
    return stream, verified_info


__all__ = [
    "NotRegularFileError",
    "PathConfinementError",
    "PathEscapeError",
    "ResolvedPathInfo",
    "SymlinkDisallowedError",
    "is_symlink_or_reparse_point",
    "open_confined_regular_file",
    "resolve_confined_path",
]
