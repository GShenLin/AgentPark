"""Cross-platform private directory and file creation helpers (0700/0600 on POSIX)."""
from __future__ import annotations

import errno
import logging
import os
from pathlib import Path
from typing import IO, Any

PRIVATE_DIR_MODE = 0o700
PRIVATE_FILE_MODE = 0o600
LOGGER = logging.getLogger(__name__)


def _is_posix() -> bool:
    return os.name != "nt"


def ensure_private_dir(path: Path | str) -> Path:
    """Ensure directory exists, applying 0o700 only to newly created directories on POSIX."""
    target = Path(path)
    if target.exists():
        if not target.is_dir():
            raise FileExistsError(f"Path exists and is not a directory: {target}")
        return target

    if not _is_posix():
        target.mkdir(parents=True, exist_ok=True)
        return target

    missing: list[Path] = []
    cursor = target
    while not cursor.exists():
        missing.append(cursor)
        parent = cursor.parent
        if parent == cursor:
            break
        cursor = parent

    for directory in reversed(missing):
        try:
            os.mkdir(directory, PRIVATE_DIR_MODE)
        except FileExistsError:
            if not directory.is_dir():
                raise
        else:
            os.chmod(directory, PRIVATE_DIR_MODE)
    return target


def open_private_file(
    path: Path | str,
    mode: str = "a",
    encoding: str | None = "utf-8",
    **kwargs: Any,
) -> IO[Any]:
    """Open a file, atomically creating new files with 0o600 on POSIX without altering existing modes."""
    open_kwargs = dict(kwargs)
    if "b" in mode:
        open_kwargs.pop("encoding", None)
    else:
        open_kwargs["encoding"] = "utf-8" if encoding is None else encoding

    if not _is_posix():
        return open(path, mode, **open_kwargs)

    def _private_opener(file_path: str, flags: int) -> int:
        return os.open(file_path, flags, PRIVATE_FILE_MODE)

    open_kwargs["opener"] = _private_opener
    return open(path, mode, **open_kwargs)


def precreate_private_file(path: Path | str) -> bool:
    """Atomically create an empty 0o600 file on POSIX if it does not exist; returns True if created."""
    if not _is_posix():
        return False
    target = Path(path)
    flags = os.O_CREAT | os.O_EXCL | os.O_RDWR | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(os.fspath(target), flags, PRIVATE_FILE_MODE)
    except FileExistsError:
        return False
    try:
        if hasattr(os, "fchmod"):
            os.fchmod(fd, PRIVATE_FILE_MODE)
    finally:
        os.close(fd)
    if not hasattr(os, "fchmod"):
        os.chmod(target, PRIVATE_FILE_MODE)
    return True


def harden_new_file(path: Path | str) -> None:
    """Apply 0o600 to a newly created non-symlink file on POSIX without symlink TOCTOU."""
    if not _is_posix():
        return
    target = Path(path)
    if hasattr(os, "fchmod") and hasattr(os, "O_NOFOLLOW"):
        flags = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
        try:
            fd = os.open(os.fspath(target), flags)
        except FileNotFoundError:
            return
        except OSError as exc:
            if exc.errno in {errno.ELOOP, getattr(errno, "EMLINK", -1)}:
                return
            LOGGER.warning("Failed to open %s for private mode hardening: %s", target, exc)
            return
        try:
            os.fchmod(fd, PRIVATE_FILE_MODE)
        except OSError as exc:
            LOGGER.warning("Failed to chmod %s to 0o600: %s", target, exc)
        finally:
            os.close(fd)
        return
    try:
        if os.path.islink(target):
            return
        os.chmod(target, PRIVATE_FILE_MODE)
    except FileNotFoundError:
        return
    except OSError as exc:
        LOGGER.warning("Failed to chmod %s to 0o600: %s", target, exc)


__all__ = [
    "PRIVATE_DIR_MODE",
    "PRIVATE_FILE_MODE",
    "ensure_private_dir",
    "harden_new_file",
    "open_private_file",
    "precreate_private_file",
]
