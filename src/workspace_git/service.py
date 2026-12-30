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
    GitRemoteInfo,
    GitStatusResponse,
    GitWorkspaceError,
)
from .files import get_diff, read_repo_file, write_repo_file
from .history import get_commit_detail, get_commit_file_diff, get_history
from .ignore import (
    ignore_git_path,
    ignore_perforce_path,
    ignore_svn_path,
    untrack_git_file,
    untrack_perforce_file,
    untrack_svn_file,
)
from .paths import require_repo_root, resolve_git_dir, resolve_repo_root, validate_repo_relative_path
from .perforce_service import (
    get_perforce_commit_detail,
    get_perforce_commit_diff,
    get_perforce_diff,
    get_perforce_history,
    get_perforce_status,
    perforce_revert_file,
    perforce_stage_files,
    perforce_submit_changes,
    perforce_sync,
    read_perforce_file,
    write_perforce_file,
)
from .runner import repo_operation_lock, run_git, run_git_network, run_git_raw
from .status_parser import parse_porcelain_v2_z
from .svn_service import (
    get_svn_commit_detail,
    get_svn_commit_diff,
    get_svn_diff,
    get_svn_history,
    get_svn_status,
    read_svn_file,
    svn_add_files,
    svn_commit_changes,
    svn_revert_file,
    svn_update,
    write_svn_file,
)
from .vcs_detect import resolve_vcs_provider


NETWORK_TIMEOUT_SECONDS = 90.0


def _attach_vcs_meta(data: dict[str, Any], vcs: str, available: list[str]) -> dict[str, Any]:
    if isinstance(data.get("status"), dict):
        data["status"] = {**data["status"], "vcs": vcs, "available_vcs": available}
    if "is_repo" in data:
        data = {**data, "vcs": vcs, "available_vcs": available}
    return data


def _execute_svn_operation(root: Path, request: GitOperationRequest) -> dict[str, Any]:
    action = request.action
    if action == "status":
        return get_svn_status(root).model_dump()
    if action == "diff":
        return get_svn_diff(root, request.path, request.scope).model_dump()
    if action == "history":
        return get_svn_history(root, limit=request.limit, skip=request.skip).model_dump()
    if action == "commit_detail":
        return get_svn_commit_detail(root, request.commit).model_dump()
    if action == "commit_diff":
        return get_svn_commit_diff(root, request.commit, request.path).model_dump()
    if action == "stage":
        return svn_add_files(root, request.paths, all_files=request.all).model_dump()
    if action == "discard":
        return svn_revert_file(root, request.path, request.scope).model_dump()
    if action == "ignore":
        return ignore_svn_path(root, request.path, request.ignore_target).model_dump()
    if action == "untrack":
        return untrack_svn_file(root, request.path).model_dump()
    if action == "commit":
        return svn_commit_changes(root, request.message).model_dump()
    if action == "pull":
        return svn_update(root).model_dump()
    if action == "read_file":
        return read_svn_file(root, request.path).model_dump()
    if action == "write_file":
        return write_svn_file(root, request.path, request.content, request.expected_sha256).model_dump()
    raise GitWorkspaceError(f"Unsupported SVN action: {action}")


def _execute_perforce_operation(root: Path, request: GitOperationRequest) -> dict[str, Any]:
    action = request.action
    cfg = request.p4_config
    if action == "status":
        return get_perforce_status(root, cfg).model_dump()
    if action == "diff":
        return get_perforce_diff(root, request.path, request.scope, cfg).model_dump()
    if action == "history":
        return get_perforce_history(root, limit=request.limit, skip=request.skip, p4_config=cfg).model_dump()
    if action == "commit_detail":
        return get_perforce_commit_detail(root, request.commit, cfg).model_dump()
    if action == "commit_diff":
        return get_perforce_commit_diff(root, request.commit, request.path, request.original_path, cfg).model_dump()
    if action == "stage":
        return perforce_stage_files(root, request.paths, all_files=request.all, p4_config=cfg).model_dump()
    if action == "discard":
        return perforce_revert_file(root, request.path, request.scope, cfg).model_dump()
    if action == "ignore":
        return ignore_perforce_path(root, request.path, request.ignore_target, cfg).model_dump()
    if action == "untrack":
        return untrack_perforce_file(root, request.path, cfg).model_dump()
    if action == "commit":
        return perforce_submit_changes(root, request.message, cfg).model_dump()
    if action == "pull":
        return perforce_sync(root, cfg).model_dump()
    if action == "read_file":
        return read_perforce_file(root, request.path, cfg).model_dump()
    if action == "write_file":
        return write_perforce_file(root, request.path, request.content, request.expected_sha256, cfg).model_dump()
    raise GitWorkspaceError(f"Unsupported Perforce action: {action}")


def execute_git_operation(workspace_path: str | Path, request: GitOperationRequest) -> dict[str, Any]:
    root = Path(workspace_path)
    if not root.exists() or not root.is_dir():
        raise GitWorkspaceError(f"Workspace directory does not exist: {workspace_path}")

    vcs, available = resolve_vcs_provider(root, request.vcs, request.p4_config)
    if vcs == "svn":
        return _attach_vcs_meta(_execute_svn_operation(root, request), vcs, available)
    if vcs == "perforce":
        return _attach_vcs_meta(_execute_perforce_operation(root, request), vcs, available)

    action = request.action
    if action == "status":
        return _attach_vcs_meta(get_status(root).model_dump(), vcs, available)
    if action == "diff":
        return get_diff(root, request.path, request.scope).model_dump()
    if action == "history":
        return get_history(root, limit=request.limit, skip=request.skip).model_dump()
    if action == "commit_detail":
        return get_commit_detail(root, request.commit).model_dump()
    if action == "commit_diff":
        return get_commit_file_diff(root, request.commit, request.path, request.original_path).model_dump()
    if action == "stage":
        return _attach_vcs_meta(stage_files(root, request.paths, all_files=request.all).model_dump(), vcs, available)
    if action == "unstage":
        return _attach_vcs_meta(unstage_files(root, request.paths, all_files=request.all).model_dump(), vcs, available)
    if action == "discard":
        return _attach_vcs_meta(discard_file(root, request.path, request.scope).model_dump(), vcs, available)
    if action == "ignore":
        return _attach_vcs_meta(
            ignore_git_path(root, request.path, request.ignore_target).model_dump(), vcs, available
        )
    if action == "untrack":
        return _attach_vcs_meta(untrack_git_file(root, request.path).model_dump(), vcs, available)
    if action == "commit":
        return _attach_vcs_meta(commit_changes(root, request.message).model_dump(), vcs, available)
    if action == "fetch":
        return _attach_vcs_meta(fetch_remote(root).model_dump(), vcs, available)
    if action == "pull":
        return _attach_vcs_meta(pull_remote(root).model_dump(), vcs, available)
    if action == "push":
        return _attach_vcs_meta(push_remote(root).model_dump(), vcs, available)
    if action == "set_remote_url":
        return _attach_vcs_meta(set_remote_url(root, request.remote_name, request.remote_url).model_dump(), vcs, available)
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
    remotes = _list_remotes(repo_root)
    remote_name, remote_url = _resolve_active_remote(remotes, parsed.upstream)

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
        remote_name=remote_name,
        remote_url=remote_url,
        remotes=remotes,
        entries=parsed.entries or [],
    )


def _list_remotes(repo_root: Path) -> list[GitRemoteInfo]:
    names_output = run_git(repo_root, ["remote"], timeout=10.0)
    names: list[str] = []
    seen: set[str] = set()
    for line in names_output.stdout.splitlines():
        name = line.strip()
        if name and name not in seen:
            seen.add(name)
            names.append(name)
    if not names:
        return []

    url_by_name: dict[str, str] = {}
    rc, raw_stdout, _ = run_git_raw(
        repo_root,
        ["config", "--null", "--get-regexp", r"^remote\..+\.url$"],
        timeout=10.0,
    )
    if rc == 0 and raw_stdout:
        for entry in raw_stdout.split(b"\x00"):
            if not entry:
                continue
            key_bytes, sep, val_bytes = entry.partition(b"\n")
            if not sep:
                continue
            key = key_bytes.decode("utf-8", errors="replace")
            if key.startswith("remote.") and key.endswith(".url"):
                name = key[len("remote.") : -len(".url")]
                if name and name not in url_by_name:
                    url_by_name[name] = val_bytes.decode("utf-8", errors="replace").strip()

    remotes: list[GitRemoteInfo] = []
    for name in names:
        url = url_by_name.get(name, "")
        if not url and not name.startswith("-"):
            fallback = run_git(repo_root, ["remote", "get-url", name], timeout=10.0, check=False)
            if fallback.returncode == 0:
                url = fallback.stdout.strip()
        remotes.append(GitRemoteInfo(name=name, url=url))
    return remotes


def _resolve_active_remote(remotes: list[GitRemoteInfo], upstream: str) -> tuple[str, str]:
    if not remotes:
        return "", ""
    if upstream:
        matches = [item for item in remotes if upstream.startswith(f"{item.name}/")]
        if matches:
            best = max(matches, key=lambda item: len(item.name))
            return best.name, best.url
    for item in remotes:
        if item.name == "origin":
            return item.name, item.url
    return remotes[0].name, remotes[0].url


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
        output = run_git_network(repo_root, ["fetch", "--prune"], timeout=NETWORK_TIMEOUT_SECONDS)
        status = get_status(workspace_path)
    return GitCommandResponse(
        ok=True, action="fetch", summary="Fetched remote updates.", stdout=output.stdout, stderr=output.stderr, status=status
    )


def pull_remote(workspace_path: Path) -> GitCommandResponse:
    repo_root = require_repo_root(workspace_path)
    with repo_operation_lock(repo_root):
        output = run_git_network(repo_root, ["pull"], timeout=NETWORK_TIMEOUT_SECONDS)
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
        output = run_git_network(repo_root, args, timeout=NETWORK_TIMEOUT_SECONDS)
        status = get_status(workspace_path)
    return GitCommandResponse(
        ok=True, action="push", summary="Pushed commits to remote.", stdout=output.stdout, stderr=output.stderr, status=status
    )


def set_remote_url(workspace_path: Path, remote_name: str, remote_url: str) -> GitCommandResponse:
    repo_root = require_repo_root(workspace_path)
    cleaned_url = str(remote_url or "").strip()
    if not cleaned_url:
        raise GitWorkspaceError("Remote URL is required.")
    if any(ch in cleaned_url for ch in ("\r", "\n", "\x00")):
        raise GitWorkspaceError("Remote URL cannot contain line breaks.")
    if cleaned_url.startswith("-"):
        raise GitWorkspaceError("Remote URL cannot start with '-'.")

    with repo_operation_lock(repo_root):
        current = get_status(workspace_path)
        remote_names = [item.name for item in current.remotes]
        target_name = str(remote_name or "").strip()
        if not target_name:
            target_name = current.remote_name or (remote_names[0] if remote_names else "origin")
        if not target_name or target_name.startswith("-") or any(ch.isspace() or ch == "\x00" for ch in target_name):
            raise GitWorkspaceError("Invalid Git remote name.")

        if target_name in remote_names:
            output = run_git(repo_root, ["remote", "set-url", target_name, cleaned_url])
            summary = f"Updated remote '{target_name}' URL."
        elif not remote_names:
            output = run_git(repo_root, ["remote", "add", target_name, cleaned_url])
            summary = f"Added remote '{target_name}'."
        else:
            raise GitWorkspaceError(f"Git remote does not exist: {target_name}")

        status = get_status(workspace_path)
    return GitCommandResponse(
        ok=True,
        action="set_remote_url",
        summary=summary,
        stdout=output.stdout,
        stderr=output.stderr,
        status=status,
    )
