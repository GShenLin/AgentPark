from __future__ import annotations

import os
from pathlib import Path, PurePosixPath
import tempfile

from .contracts import GitWorkspaceError
from .runner import run_git
from .status_parser import is_binary_bytes


MAX_EDIT_BYTES = 512 * 1024


def resolve_repo_root(workspace_path: Path) -> Path | None:
    output = run_git(workspace_path, ["rev-parse", "--show-toplevel"], check=False, timeout=10.0)
    if output.returncode != 0:
        return None
    raw = output.stdout.strip()
    if not raw:
        return None
    return Path(raw).resolve()


def require_repo_root(workspace_path: Path) -> Path:
    repo_root = resolve_repo_root(workspace_path)
    if repo_root is None:
        raise GitWorkspaceError("Current workspace directory is not a Git repository.")
    return repo_root


def resolve_git_dir(repo_root: Path) -> Path | None:
    output = run_git(repo_root, ["rev-parse", "--git-dir"], check=False, timeout=10.0)
    if output.returncode != 0:
        return None
    raw = output.stdout.strip()
    if not raw:
        return None
    candidate = Path(raw)
    return candidate if candidate.is_absolute() else (repo_root / candidate).resolve()


def validate_repo_relative_path(repo_root: Path, rel_path: str) -> tuple[str, Path]:
    cleaned = str(rel_path or "").strip().replace("\\", "/")
    if not cleaned or "\x00" in cleaned:
        raise GitWorkspaceError("A valid repository-relative file path is required.")
    if cleaned.startswith("/") or (len(cleaned) >= 2 and cleaned[1] == ":"):
        raise GitWorkspaceError(f"Absolute paths are not allowed: {rel_path}")

    posix = PurePosixPath(cleaned)
    parts = posix.parts
    if not parts or any(part in {"", ".", ".."} for part in parts):
        raise GitWorkspaceError(f"Path must stay inside repository root: {rel_path}")
    if parts[0].lower() == ".git":
        raise GitWorkspaceError("Operations inside .git metadata directory are not allowed.")

    normalized = "/".join(parts)
    resolved_root = repo_root.resolve()
    target = (resolved_root / Path(*parts)).resolve(strict=False)
    try:
        target.relative_to(resolved_root)
    except ValueError as exc:
        raise GitWorkspaceError(f"Path escapes repository root: {rel_path}") from exc
    return normalized, target


def check_editable(target: Path) -> tuple[bool, str]:
    if not target.exists():
        return False, "deleted"
    if not target.is_file():
        return False, "not_a_file"
    if target.stat().st_size > MAX_EDIT_BYTES:
        return False, "too_large"
    try:
        with open(target, "rb") as handle:
            sample = handle.read(8192)
    except OSError:
        return False, "unreadable"
    if is_binary_bytes(sample):
        return False, "binary"
    return True, ""


def atomic_write_bytes(target: Path, data: bytes) -> None:
    fd, tmp_path = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise
