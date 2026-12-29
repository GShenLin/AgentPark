from __future__ import annotations

import os
from pathlib import Path
import re
import shutil
import stat

from .contracts import (
    GitCommandResponse,
    GitCommitDetailResponse,
    GitCommitFileEntry,
    GitCommitRef,
    GitDiffResponse,
    GitDiffScope,
    GitHistoryCommit,
    GitHistoryResponse,
    GitStatusEntry,
    GitStatusResponse,
    GitWorkspaceError,
    PerforceConnectionConfig,
)
from .files import read_repo_file, write_repo_file
from .paths import check_editable, validate_repo_relative_path
from .perforce_parser import (
    client_file_to_rel_path,
    epoch_to_iso,
    normalize_p4_unified_diff,
    p4_action_to_code,
    p4_base_args,
    parse_p4_changelist,
    parse_ztag_records,
    split_p4_desc,
)
from .runner import MAX_GIT_OUTPUT_BYTES, repo_operation_lock
from .status_parser import build_untracked_unified_diff, is_binary_bytes
from .vcs_detect import run_vcs_command


_P4_NETWORK_TIMEOUT = 90.0
_P4_LOCAL_TIMEOUT = 25.0


def _p4_available() -> bool:
    return shutil.which("p4") is not None


def _path_is_within(child: Path, parent: Path) -> bool:
    child_norm = os.path.normcase(str(child.resolve()))
    parent_norm = os.path.normcase(str(parent.resolve()))
    if child_norm == parent_norm:
        return True
    sep = os.sep
    prefix = parent_norm if parent_norm.endswith(sep) else parent_norm + sep
    return child_norm.startswith(prefix)


def _read_p4_info(
    workspace_path: Path,
    p4_config: PerforceConnectionConfig | None,
) -> tuple[dict[str, str] | None, str]:
    if not _p4_available():
        return None, "p4_not_installed"
    output = run_vcs_command(
        "p4",
        workspace_path,
        [*p4_base_args(p4_config), "-ztag", "info"],
        timeout=15.0,
        check=False,
    )
    if output.returncode != 0:
        detail = output.stderr.strip() or output.stdout.strip() or "p4_connection_failed"
        return None, detail
    records = parse_ztag_records(output.stdout)
    if not records:
        return None, "not_p4_workspace"
    info = records[0]
    client_name = info.get("clientName", "").strip()
    client_root = info.get("clientRoot", "").strip()
    if not client_name or client_name == "*unknown*" or not client_root:
        return None, "not_p4_workspace"
    root_path = Path(client_root)
    if not root_path.exists() or not _path_is_within(workspace_path, root_path):
        return None, "outside_p4_client_root"
    return info, ""


def _require_p4_info(
    workspace_path: Path,
    p4_config: PerforceConnectionConfig | None,
) -> tuple[Path, dict[str, str]]:
    info, reason = _read_p4_info(workspace_path, p4_config)
    if info is None:
        if reason == "p4_not_installed":
            raise GitWorkspaceError("Perforce CLI (p4) is not installed or not in PATH.")
        if reason in {"not_p4_workspace", "outside_p4_client_root"}:
            raise GitWorkspaceError("Current workspace is not mapped to an active Perforce client.")
        raise GitWorkspaceError(f"Perforce connection error: {reason}")
    return Path(info["clientRoot"]).resolve(), info


def get_perforce_status(
    workspace_path: Path,
    p4_config: PerforceConnectionConfig | None = None,
) -> GitStatusResponse:
    info, reason = _read_p4_info(workspace_path, p4_config)
    if info is None:
        return GitStatusResponse(
            vcs="perforce",
            is_repo=False,
            workspace_path=str(workspace_path),
            p4_config=p4_config,
            cli_available=reason != "p4_not_installed",
            unavailable_reason=reason,
        )

    client_root = Path(info["clientRoot"]).resolve()
    client_name = info.get("clientName", "").strip()
    server_addr = info.get("serverAddress", "").strip()
    stream = info.get("clientStream", "").strip()

    opened_out = run_vcs_command(
        "p4",
        client_root,
        [*p4_base_args(p4_config), "-ztag", "opened", "..."],
        timeout=_P4_LOCAL_TIMEOUT,
        check=False,
    )
    entries: list[GitStatusEntry] = []
    if opened_out.returncode == 0 and opened_out.stdout.strip():
        for rec in parse_ztag_records(opened_out.stdout):
            client_file = rec.get("clientFile", "").strip()
            depot_file = rec.get("depotFile", "").strip()
            action = rec.get("action", "edit").strip()
            if not client_file and not depot_file:
                continue
            rel_path = client_file_to_rel_path(client_file or depot_file, client_name)
            code = p4_action_to_code(action)
            entries.append(
                GitStatusEntry(
                    path=rel_path,
                    index_status=code,
                    worktree_status="",
                    staged=True,
                    unstaged=False,
                    untracked=False,
                    conflicted=False,
                )
            )
    entries.sort(key=lambda item: item.path)

    return GitStatusResponse(
        vcs="perforce",
        is_repo=True,
        workspace_path=str(workspace_path),
        repo_root=str(client_root),
        branch=stream or client_name,
        upstream=server_addr,
        remote_name=client_name,
        remote_url=server_addr,
        entries=entries,
        p4_config=p4_config,
        cli_available=True,
    )


def _build_local_added_diff(normalized: str, target: Path, scope: GitDiffScope) -> GitDiffResponse:
    editable, not_editable_reason = check_editable(target)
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
            editable=False,
            not_editable_reason="binary",
        )
    text = raw.decode("utf-8", errors="replace")
    return GitDiffResponse(
        path=normalized,
        scope=scope,
        patch=build_untracked_unified_diff(normalized, text),
        truncated=truncated,
        editable=editable,
        not_editable_reason=not_editable_reason,
    )


def get_perforce_diff(
    workspace_path: Path,
    rel_path: str,
    scope: GitDiffScope,
    p4_config: PerforceConnectionConfig | None = None,
) -> GitDiffResponse:
    client_root, _ = _require_p4_info(workspace_path, p4_config)
    normalized, target = validate_repo_relative_path(client_root, rel_path)
    if scope == "untracked":
        return _build_local_added_diff(normalized, target, scope)

    editable, not_editable_reason = check_editable(target)
    output = run_vcs_command(
        "p4",
        client_root,
        [*p4_base_args(p4_config), "diff", "-du", str(target)],
        timeout=_P4_LOCAL_TIMEOUT,
        check=False,
    )
    raw_patch = output.stdout
    if not raw_patch.strip() and target.exists() and target.is_file():
        return _build_local_added_diff(normalized, target, scope)
    is_binary = "(binary)" in raw_patch.splitlines()[0] if raw_patch.strip() else False
    if is_binary:
        editable = False
        not_editable_reason = "binary"
    patch = "" if is_binary else normalize_p4_unified_diff(raw_patch, normalized)
    return GitDiffResponse(
        path=normalized,
        scope=scope,
        patch=patch,
        is_binary=is_binary,
        truncated=output.truncated,
        editable=editable,
        not_editable_reason=not_editable_reason,
    )


def get_perforce_history(
    workspace_path: Path,
    limit: int = 80,
    skip: int = 0,
    p4_config: PerforceConnectionConfig | None = None,
) -> GitHistoryResponse:
    info, _ = _read_p4_info(workspace_path, p4_config)
    if info is None:
        return GitHistoryResponse(commits=[], has_more=False)
    client_root = Path(info["clientRoot"]).resolve()
    safe_limit = max(1, min(200, int(limit or 80)))
    safe_skip = max(0, int(skip or 0))
    fetch_count = safe_skip + safe_limit + 1

    output = run_vcs_command(
        "p4",
        client_root,
        [*p4_base_args(p4_config), "-ztag", "changes", "-s", "submitted", "-l", "-m", str(fetch_count), "..."],
        timeout=_P4_NETWORK_TIMEOUT,
        check=False,
    )
    if output.returncode != 0 or not output.stdout.strip():
        return GitHistoryResponse(commits=[], has_more=False)

    records = parse_ztag_records(output.stdout)
    sliced = records[safe_skip : safe_skip + safe_limit + 1]
    has_more = len(sliced) > safe_limit
    page = sliced[:safe_limit]
    branch_label = info.get("clientStream", "").strip() or info.get("clientName", "").strip()

    commits: list[GitHistoryCommit] = []
    for idx, rec in enumerate(page):
        cl = rec.get("change", "").strip()
        if not cl:
            continue
        subject, _ = split_p4_desc(rec.get("desc", ""))
        is_head = safe_skip == 0 and idx == 0
        refs = [GitCommitRef(name=branch_label, kind="head")] if (is_head and branch_label) else []
        parents: list[str] = []
        if idx + 1 < len(page) and page[idx + 1].get("change", "").strip():
            parents.append(f"@{page[idx + 1]['change'].strip()}")
        elif has_more and len(sliced) > safe_limit and sliced[safe_limit].get("change", "").strip():
            parents.append(f"@{sliced[safe_limit]['change'].strip()}")
        commits.append(
            GitHistoryCommit(
                hash=f"@{cl}",
                short_hash=f"@{cl}",
                parents=parents,
                subject=subject,
                author_name=rec.get("user", "").strip(),
                authored_at=epoch_to_iso(rec.get("time", "")),
                refs=refs,
                is_head=is_head,
            )
        )
    return GitHistoryResponse(commits=commits, has_more=has_more)


def _depot_path_to_rel(depot_path: str, client_root: Path, p4_config: PerforceConnectionConfig | None) -> str:
    where_out = run_vcs_command(
        "p4",
        client_root,
        [*p4_base_args(p4_config), "-ztag", "where", depot_path],
        timeout=10.0,
        check=False,
    )
    if where_out.returncode == 0 and where_out.stdout.strip():
        recs = parse_ztag_records(where_out.stdout)
        if recs:
            local_path = recs[0].get("path", "").strip()
            if local_path:
                try:
                    return Path(local_path).resolve(strict=False).relative_to(client_root).as_posix()
                except ValueError:
                    pass
    return depot_path.lstrip("/")


def get_perforce_commit_detail(
    workspace_path: Path,
    commit: str,
    p4_config: PerforceConnectionConfig | None = None,
) -> GitCommitDetailResponse:
    client_root, info = _require_p4_info(workspace_path, p4_config)
    cl = parse_p4_changelist(commit)
    output = run_vcs_command(
        "p4",
        client_root,
        [*p4_base_args(p4_config), "-ztag", "describe", "-s", cl],
        timeout=_P4_NETWORK_TIMEOUT,
        check=True,
    )
    records = parse_ztag_records(output.stdout)
    if not records:
        raise GitWorkspaceError(f"Perforce changelist not found: @{cl}")
    rec = records[0]
    subject, body = split_p4_desc(rec.get("desc", ""))

    files: list[GitCommitFileEntry] = []
    idx = 0
    while f"depotFile{idx}" in rec:
        depot_file = rec[f"depotFile{idx}"].strip()
        action = rec.get(f"action{idx}", "edit").strip()
        rel_path = _depot_path_to_rel(depot_file, client_root, p4_config)
        files.append(GitCommitFileEntry(path=rel_path, original_path=depot_file, status=p4_action_to_code(action)))
        idx += 1

    branch_label = info.get("clientStream", "").strip() or info.get("clientName", "").strip()
    return GitCommitDetailResponse(
        hash=f"@{cl}",
        short_hash=f"@{cl}",
        parents=[],
        subject=subject,
        body=body,
        author_name=rec.get("user", "").strip(),
        authored_at=epoch_to_iso(rec.get("time", "")),
        refs=[GitCommitRef(name=branch_label, kind="branch")] if branch_label else [],
        is_head=False,
        files=files,
    )


def get_perforce_commit_diff(
    workspace_path: Path,
    commit: str,
    rel_path: str,
    original_path: str = "",
    p4_config: PerforceConnectionConfig | None = None,
) -> GitDiffResponse:
    client_root, _ = _require_p4_info(workspace_path, p4_config)
    cl = parse_p4_changelist(commit)
    normalized, _ = validate_repo_relative_path(client_root, rel_path)
    output = run_vcs_command(
        "p4",
        client_root,
        [*p4_base_args(p4_config), "describe", "-du", cl],
        timeout=_P4_NETWORK_TIMEOUT,
        check=True,
    )
    target_depot = original_path.strip()
    sections = re.split(r"(?m)^==== ", output.stdout)
    matched_body = ""
    is_binary = False
    for section in sections[1:]:
        header, _, body = section.partition("\n")
        depot_part = header.split("#", 1)[0].strip()
        if (target_depot and depot_part == target_depot) or depot_part.endswith(f"/{normalized}"):
            if "(binary" in header.lower():
                is_binary = True
            matched_body = f"==== {header}\n{body}"
            break

    patch = "" if (is_binary or not matched_body.strip()) else normalize_p4_unified_diff(matched_body, normalized)
    return GitDiffResponse(
        path=normalized,
        scope="commit",
        patch=patch,
        is_binary=is_binary,
        truncated=output.truncated,
        editable=False,
        not_editable_reason="binary" if is_binary else "readonly_commit",
    )


def perforce_stage_files(
    workspace_path: Path,
    paths: list[str],
    *,
    all_files: bool = False,
    p4_config: PerforceConnectionConfig | None = None,
) -> GitCommandResponse:
    client_root, _ = _require_p4_info(workspace_path, p4_config)
    with repo_operation_lock(client_root):
        if all_files:
            output = run_vcs_command(
                "p4",
                client_root,
                [*p4_base_args(p4_config), "reconcile", "..."],
                timeout=_P4_NETWORK_TIMEOUT,
                check=True,
            )
            summary = "Reconciled workspace files in Perforce."
        else:
            targets = [str(validate_repo_relative_path(client_root, item)[1]) for item in paths]
            if not targets:
                raise GitWorkspaceError("Select at least one file to open/add.")
            output = run_vcs_command(
                "p4",
                client_root,
                [*p4_base_args(p4_config), "reconcile", *targets],
                timeout=_P4_LOCAL_TIMEOUT,
                check=True,
            )
            summary = f"Opened/added {len(targets)} file(s) in Perforce."
        status = get_perforce_status(workspace_path, p4_config)
    return GitCommandResponse(
        ok=True, action="stage", summary=summary, stdout=output.stdout, stderr=output.stderr, status=status
    )


def perforce_revert_file(
    workspace_path: Path,
    rel_path: str,
    scope: GitDiffScope,
    p4_config: PerforceConnectionConfig | None = None,
) -> GitCommandResponse:
    client_root, _ = _require_p4_info(workspace_path, p4_config)
    normalized, target = validate_repo_relative_path(client_root, rel_path)
    with repo_operation_lock(client_root):
        if scope == "untracked":
            if target.is_dir() and not target.is_symlink():
                shutil.rmtree(target)
            elif target.exists() or target.is_symlink():
                target.unlink()
            status = get_perforce_status(workspace_path, p4_config)
            return GitCommandResponse(
                ok=True, action="discard", summary=f"Deleted untracked file: {normalized}", status=status
            )
        output = run_vcs_command(
            "p4",
            client_root,
            [*p4_base_args(p4_config), "revert", str(target)],
            timeout=_P4_LOCAL_TIMEOUT,
            check=True,
        )
        status = get_perforce_status(workspace_path, p4_config)
    return GitCommandResponse(
        ok=True,
        action="discard",
        summary=f"Reverted Perforce file: {normalized}",
        stdout=output.stdout,
        stderr=output.stderr,
        status=status,
    )


def perforce_submit_changes(
    workspace_path: Path,
    message: str,
    p4_config: PerforceConnectionConfig | None = None,
) -> GitCommandResponse:
    client_root, _ = _require_p4_info(workspace_path, p4_config)
    cleaned = str(message or "").strip()
    if not cleaned:
        raise GitWorkspaceError("Submit description is required.")
    with repo_operation_lock(client_root):
        output = run_vcs_command(
            "p4",
            client_root,
            [*p4_base_args(p4_config), "submit", "-d", cleaned],
            timeout=_P4_NETWORK_TIMEOUT,
            check=True,
        )
        status = get_perforce_status(workspace_path, p4_config)
    return GitCommandResponse(
        ok=True,
        action="commit",
        summary="Submitted changelist to Perforce.",
        stdout=output.stdout,
        stderr=output.stderr,
        status=status,
    )


def perforce_sync(
    workspace_path: Path,
    p4_config: PerforceConnectionConfig | None = None,
) -> GitCommandResponse:
    client_root, _ = _require_p4_info(workspace_path, p4_config)
    with repo_operation_lock(client_root):
        output = run_vcs_command(
            "p4",
            client_root,
            [*p4_base_args(p4_config), "sync", "..."],
            timeout=_P4_NETWORK_TIMEOUT,
            check=True,
        )
        status = get_perforce_status(workspace_path, p4_config)
    return GitCommandResponse(
        ok=True,
        action="pull",
        summary="Synced Perforce workspace.",
        stdout=output.stdout,
        stderr=output.stderr,
        status=status,
    )


def read_perforce_file(
    workspace_path: Path,
    rel_path: str,
    p4_config: PerforceConnectionConfig | None = None,
):
    client_root, _ = _require_p4_info(workspace_path, p4_config)
    return read_repo_file(workspace_path, rel_path, repo_root=client_root)


def write_perforce_file(
    workspace_path: Path,
    rel_path: str,
    content: str,
    expected_sha256: str,
    p4_config: PerforceConnectionConfig | None = None,
):
    client_root, _ = _require_p4_info(workspace_path, p4_config)

    def ensure_checkout(root: Path, _normalized: str, target: Path) -> None:
        run_vcs_command(
            "p4",
            root,
            [*p4_base_args(p4_config), "edit", str(target)],
            timeout=15.0,
            check=False,
        )
        try:
            mode = target.stat().st_mode
            if not (mode & stat.S_IWRITE):
                os.chmod(target, mode | stat.S_IWRITE)
        except OSError:
            pass

    return write_repo_file(
        workspace_path,
        rel_path,
        content,
        expected_sha256,
        repo_root=client_root,
        before_write=ensure_checkout,
    )
