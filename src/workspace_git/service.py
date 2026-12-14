from __future__ import annotations

from pathlib import Path
import shutil
from typing import Any

from .contracts import (
    GitCommandError,
    GitCommandResponse,
    GitConflictError,
    GitDiffScope,
    GitOperationRequest,
    GitRemoteEnvelope,
    GitStatusResponse,
    GitWorkspaceError,
)
from .files import get_diff, read_repo_file, write_repo_file
from .paths import require_repo_root, resolve_git_dir, resolve_repo_root, validate_repo_relative_path
from .runner import repo_operation_lock, run_git, run_git_raw
from .status_parser import parse_porcelain_v2_z


NETWORK_TIMEOUT_SECONDS = 90.0


def execute_git_operation(workspace_path: str | Path, request: GitOperationRequest) -> dict[str, Any]:
    root = Path(workspace_path)
    if not root.exists() or not root.is_dir():
        raise GitWorkspaceError(f"Workspace directory does not exist: {workspace_path}")

    action = request.action
    if action == "status":
        return get_status(root).model_dump()
    if action == "diff":
        return get_diff(root, request.path, request.scope).model_dump()
    if action == "stage":
        return stage_files(root, request.paths, all_files=request.all).model_dump()
    if action == "unstage":
        return unstage_files(root, request.paths, all_files=request.all).model_dump()
    if action == "discard":
        return discard_file(root, request.path, request.scope).model_dump()
    if action == "commit":
        return commit_changes(root, request.message).model_dump()
    if action == "fetch":
        return fetch_remote(root).model_dump()
    if action == "pull":
        return pull_remote(root).model_dump()
    if action == "push":
        return push_remote(root).model_dump()
    if action == "read_file":
        return read_repo_file(root, request.path).model_dump()
    if action == "write_file":
        return write_repo_file(root, request.path, request.content, request.expected_sha256).model_dump()
    raise GitWorkspaceError(f"Unsupported Git action: {action}")


def execute_git_envelope(workspace_path: str | Path, arguments: dict[str, Any]) -> str:
    try:
        request = GitOperationRequest.model_validate(arguments)
        data = execute_git_operation(workspace_path, request)
        return GitRemoteEnvelope(ok=True, data=data).model_dump_json()
    except GitConflictError as exc:
        return GitRemoteEnvelope(ok=False, error_kind="conflict", message=str(exc)).model_dump_json()
    except GitCommandError as exc:
        return GitRemoteEnvelope(
            ok=False,
            error_kind="command",
            message=str(exc),
            stdout=exc.stdout,
            stderr=exc.stderr,
            returncode=exc.returncode,
        ).model_dump_json()
    except GitWorkspaceError as exc:
        return GitRemoteEnvelope(ok=False, error_kind="workspace", message=str(exc)).model_dump_json()


def unwrap_git_envelope(raw_json: str) -> dict[str, Any]:
    envelope = GitRemoteEnvelope.model_validate_json(raw_json)
    if envelope.ok:
        if envelope.data is None:
            raise GitWorkspaceError("Remote Git response was missing data.")
        return envelope.data
    if envelope.error_kind == "conflict":
        raise GitConflictError(envelope.message)
    if envelope.error_kind == "command":
        raise GitCommandError(
            envelope.message,
            stdout=envelope.stdout,
            stderr=envelope.stderr,
            returncode=envelope.returncode or 1,
        )
    raise GitWorkspaceError(envelope.message or "Remote Git operation failed.")


def get_status(workspace_path: Path) -> GitStatusResponse:
    repo_root = resolve_repo_root(workspace_path)
    if repo_root is None:
        return GitStatusResponse(is_repo=False, workspace_path=str(workspace_path))

    returncode, stdout, stderr = run_git_raw(
        repo_root,
        ["status", "--porcelain=v2", "--branch", "-z", "--untracked-files=all"],
        timeout=20.0,
    )
    if returncode != 0:
        detail = stderr.decode("utf-8", errors="replace").strip() or "Failed to read git status."
        raise GitCommandError(detail, stderr=detail, returncode=returncode)

    parsed = parse_porcelain_v2_z(stdout)
    git_dir = resolve_git_dir(repo_root)
    merging = bool(git_dir and (git_dir / "MERGE_HEAD").exists())
    rebasing = bool(git_dir and ((git_dir / "rebase-merge").exists() or (git_dir / "rebase-apply").exists()))

    return GitStatusResponse(
        is_repo=True,
        workspace_path=str(workspace_path),
        repo_root=str(repo_root),
        branch=parsed.branch,
        upstream=parsed.upstream,
        ahead=parsed.ahead,
        behind=parsed.behind,
        detached=parsed.detached,
        has_commits=parsed.has_commits,
        merging=merging,
        rebasing=rebasing,
        entries=parsed.entries or [],
    )


def stage_files(workspace_path: Path, paths: list[str], *, all_files: bool = False) -> GitCommandResponse:
    repo_root = require_repo_root(workspace_path)
    with repo_operation_lock(repo_root):
        if all_files:
            output = run_git(repo_root, ["add", "-A"])
            summary = "Staged all changes."
        else:
            normalized = [validate_repo_relative_path(repo_root, item)[0] for item in paths]
            if not normalized:
                raise GitWorkspaceError("Select at least one file to stage.")
            output = run_git(repo_root, ["add", "--", *normalized])
            summary = f"Staged {len(normalized)} file(s)."
        status = get_status(workspace_path)
    return GitCommandResponse(
        ok=True, action="stage", summary=summary, stdout=output.stdout, stderr=output.stderr, status=status
    )


def unstage_files(workspace_path: Path, paths: list[str], *, all_files: bool = False) -> GitCommandResponse:
    repo_root = require_repo_root(workspace_path)
    with repo_operation_lock(repo_root):
        current = get_status(workspace_path)
        if all_files:
            if current.has_commits:
                output = run_git(repo_root, ["restore", "--staged", "."])
            else:
                output = run_git(repo_root, ["rm", "--cached", "-r", "--ignore-unmatch", "."])
            summary = "Unstaged all changes."
        else:
            normalized = [validate_repo_relative_path(repo_root, item)[0] for item in paths]
            if not normalized:
                raise GitWorkspaceError("Select at least one file to unstage.")
            if current.has_commits:
                output = run_git(repo_root, ["restore", "--staged", "--", *normalized])
            else:
                output = run_git(repo_root, ["rm", "--cached", "--ignore-unmatch", "--", *normalized])
            summary = f"Unstaged {len(normalized)} file(s)."
        status = get_status(workspace_path)
    return GitCommandResponse(
        ok=True, action="unstage", summary=summary, stdout=output.stdout, stderr=output.stderr, status=status
    )


def discard_file(workspace_path: Path, rel_path: str, scope: GitDiffScope) -> GitCommandResponse:
    repo_root = require_repo_root(workspace_path)
    normalized, target = validate_repo_relative_path(repo_root, rel_path)
    with repo_operation_lock(repo_root):
        current = get_status(workspace_path)
        if scope == "untracked":
            tracked = run_git(repo_root, ["ls-files", "--error-unmatch", "--", normalized], check=False)
            if tracked.returncode == 0:
                raise GitWorkspaceError(f"File is tracked by Git and cannot be removed as untracked: {normalized}")
            if target.is_dir() and not target.is_symlink():
                shutil.rmtree(target)
            elif target.exists() or target.is_symlink():
                target.unlink()
            status = get_status(workspace_path)
            return GitCommandResponse(
                ok=True, action="discard", summary=f"Deleted untracked file: {normalized}", status=status
            )

        if scope == "staged":
            in_head = current.has_commits and (
                run_git(repo_root, ["cat-file", "-e", f"HEAD:{normalized}"], check=False).returncode == 0
            )
            if in_head:
                output = run_git(repo_root, ["restore", "--source=HEAD", "--staged", "--worktree", "--", normalized])
            else:
                output = run_git(repo_root, ["rm", "--cached", "--force", "--", normalized])
                if target.exists() or target.is_symlink():
                    target.unlink()
        else:
            output = run_git(repo_root, ["restore", "--worktree", "--", normalized])

        status = get_status(workspace_path)
    return GitCommandResponse(
        ok=True,
        action="discard",
        summary=f"Reverted changes: {normalized}",
        stdout=output.stdout,
        stderr=output.stderr,
        status=status,
    )


def commit_changes(workspace_path: Path, message: str) -> GitCommandResponse:
    repo_root = require_repo_root(workspace_path)
    cleaned = str(message or "").strip()
    if not cleaned:
        raise GitWorkspaceError("Commit message is required.")
    with repo_operation_lock(repo_root):
        output = run_git(
            repo_root,
            ["commit", "-F", "-"],
            input_bytes=(cleaned + "\n").encode("utf-8"),
            timeout=30.0,
        )
        status = get_status(workspace_path)
    return GitCommandResponse(
        ok=True, action="commit", summary="Committed staged changes.", stdout=output.stdout, stderr=output.stderr, status=status
    )


def fetch_remote(workspace_path: Path) -> GitCommandResponse:
    repo_root = require_repo_root(workspace_path)
    with repo_operation_lock(repo_root):
        output = run_git(repo_root, ["fetch", "--prune"], timeout=NETWORK_TIMEOUT_SECONDS)
        status = get_status(workspace_path)
    return GitCommandResponse(
        ok=True, action="fetch", summary="Fetched remote updates.", stdout=output.stdout, stderr=output.stderr, status=status
    )


def pull_remote(workspace_path: Path) -> GitCommandResponse:
    repo_root = require_repo_root(workspace_path)
    with repo_operation_lock(repo_root):
        output = run_git(repo_root, ["pull"], timeout=NETWORK_TIMEOUT_SECONDS)
        status = get_status(workspace_path)
    return GitCommandResponse(
        ok=True, action="pull", summary="Pulled remote changes.", stdout=output.stdout, stderr=output.stderr, status=status
    )


def push_remote(workspace_path: Path) -> GitCommandResponse:
    repo_root = require_repo_root(workspace_path)
    with repo_operation_lock(repo_root):
        current = get_status(workspace_path)
        remotes = [line.strip() for line in run_git(repo_root, ["remote"]).stdout.splitlines() if line.strip()]
        if not remotes:
            raise GitWorkspaceError("No Git remote is configured for this repository.")
        if current.upstream:
            args = ["push"]
        elif current.branch and not current.detached:
            remote_name = "origin" if "origin" in remotes else remotes[0]
            args = ["push", "--set-upstream", remote_name, current.branch]
        else:
            args = ["push"]
        output = run_git(repo_root, args, timeout=NETWORK_TIMEOUT_SECONDS)
        status = get_status(workspace_path)
    return GitCommandResponse(
        ok=True, action="push", summary="Pushed commits to remote.", stdout=output.stdout, stderr=output.stderr, status=status
    )
