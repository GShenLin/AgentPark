from __future__ import annotations

import hashlib
from pathlib import Path

from .contracts import (
    GitConflictError,
    GitDiffResponse,
    GitDiffScope,
    GitFileContentResponse,
    GitWorkspaceError,
)
from .paths import MAX_EDIT_BYTES, atomic_write_bytes, check_editable, require_repo_root, validate_repo_relative_path
from .runner import MAX_GIT_OUTPUT_BYTES, repo_operation_lock, run_git
from .status_parser import build_untracked_unified_diff, is_binary_bytes


DIFF_TIMEOUT_SECONDS = 25.0


def get_diff(workspace_path: Path, rel_path: str, scope: GitDiffScope) -> GitDiffResponse:
    repo_root = require_repo_root(workspace_path)
    normalized, target = validate_repo_relative_path(repo_root, rel_path)
    editable, not_editable_reason = check_editable(target)

    if scope == "untracked":
        if not target.exists() or not target.is_file():
            return GitDiffResponse(
                path=normalized,
                scope=scope,
                patch="",
                editable=False,
                not_editable_reason=not_editable_reason or "deleted",
            )
        size = target.stat().st_size
        truncated = size > MAX_GIT_OUTPUT_BYTES
        with open(target, "rb") as handle:
            raw = handle.read(MAX_GIT_OUTPUT_BYTES)
        if is_binary_bytes(raw):
            return GitDiffResponse(
                path=normalized,
                scope=scope,
                patch="",
                is_binary=True,
                truncated=False,
                editable=False,
                not_editable_reason="binary",
            )
        text = raw.decode("utf-8", errors="replace")
        return GitDiffResponse(
            path=normalized,
            scope=scope,
            patch=build_untracked_unified_diff(normalized, text),
            is_binary=False,
            truncated=truncated,
            editable=editable,
            not_editable_reason=not_editable_reason,
        )

    args = ["diff", "--no-color", "--no-ext-diff", "--unified=5"]
    if scope == "staged":
        args.append("--cached")
    args.extend(["--", normalized])
    output = run_git(repo_root, args, timeout=DIFF_TIMEOUT_SECONDS, check=True)
    patch = output.stdout
    is_binary = _diff_indicates_binary(patch)
    if is_binary:
        editable = False
        not_editable_reason = "binary"
    return GitDiffResponse(
        path=normalized,
        scope=scope,
        patch="" if is_binary else patch,
        is_binary=is_binary,
        truncated=output.truncated,
        editable=editable,
        not_editable_reason=not_editable_reason,
    )


def _diff_indicates_binary(patch: str) -> bool:
    for line in patch.splitlines():
        if line.startswith("Binary files ") and line.endswith(" differ"):
            return True
        if line == "GIT binary patch":
            return True
    return False


def read_repo_file(
    workspace_path: Path,
    rel_path: str,
    *,
    repo_root: Path | None = None,
) -> GitFileContentResponse:
    root = repo_root if repo_root is not None else require_repo_root(workspace_path)
    normalized, target = validate_repo_relative_path(root, rel_path)
    if not target.exists() or not target.is_file():
        raise GitWorkspaceError(f"File does not exist: {normalized}")
    if target.stat().st_size > MAX_EDIT_BYTES:
        raise GitWorkspaceError(f"File exceeds the {MAX_EDIT_BYTES // 1024}KB inline editor limit.")
    raw = target.read_bytes()
    if is_binary_bytes(raw):
        raise GitWorkspaceError("Binary files cannot be edited inline.")
    try:
        decoded = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise GitWorkspaceError("Only UTF-8 text files can be edited inline.") from exc
    line_ending = "crlf" if b"\r\n" in raw else "lf"
    return GitFileContentResponse(
        path=normalized,
        content=decoded.replace("\r\n", "\n"),
        sha256=hashlib.sha256(raw).hexdigest(),
        line_ending=line_ending,
        size_bytes=len(raw),
    )


def write_repo_file(
    workspace_path: Path,
    rel_path: str,
    content: str,
    expected_sha256: str,
    *,
    repo_root: Path | None = None,
    before_write=None,
) -> GitFileContentResponse:
    root = repo_root if repo_root is not None else require_repo_root(workspace_path)
    normalized, target = validate_repo_relative_path(root, rel_path)
    if not expected_sha256:
        raise GitWorkspaceError("expected_sha256 is required to save file safely.")

    with repo_operation_lock(root):
        if not target.exists() or not target.is_file():
            raise GitConflictError(f"File no longer exists on disk: {normalized}")
        current_raw = target.read_bytes()
        current_sha = hashlib.sha256(current_raw).hexdigest()
        if current_sha != expected_sha256:
            raise GitConflictError("File changed on disk after it was loaded. Refresh before saving.")

        line_ending = "crlf" if b"\r\n" in current_raw else "lf"
        normalized_content = content.replace("\r\n", "\n")
        encoded_text = normalized_content.replace("\n", "\r\n") if line_ending == "crlf" else normalized_content
        encoded_bytes = encoded_text.encode("utf-8")
        if len(encoded_bytes) > MAX_EDIT_BYTES:
            raise GitWorkspaceError(f"Content exceeds the {MAX_EDIT_BYTES // 1024}KB inline editor limit.")

        if before_write is not None:
            before_write(root, normalized, target)
        atomic_write_bytes(target, encoded_bytes)
        new_sha = hashlib.sha256(encoded_bytes).hexdigest()

    return GitFileContentResponse(
        path=normalized,
        content=normalized_content,
        sha256=new_sha,
        line_ending=line_ending,
        size_bytes=len(encoded_bytes),
    )
