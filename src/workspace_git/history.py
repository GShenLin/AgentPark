from __future__ import annotations

from pathlib import Path
import re

from .contracts import (
    GitCommandError,
    GitCommitDetailResponse,
    GitCommitFileEntry,
    GitCommitRef,
    GitDiffResponse,
    GitHistoryCommit,
    GitHistoryResponse,
    GitWorkspaceError,
)
from .paths import require_repo_root, resolve_repo_root, validate_repo_relative_path
from .runner import run_git, run_git_raw


_COMMIT_SHA_RE = re.compile(r"^[0-9a-fA-F]{4,64}$")
_MAX_HISTORY_LIMIT = 200
_DEFAULT_HISTORY_LIMIT = 80
_HISTORY_TIMEOUT_SECONDS = 25.0


def validate_commit_hash(commit: str) -> str:
    cleaned = str(commit or "").strip()
    if not _COMMIT_SHA_RE.fullmatch(cleaned):
        raise GitWorkspaceError(f"Invalid Git commit hash: {commit}")
    return cleaned


def _list_remote_names(repo_root: Path) -> set[str]:
    res = run_git(repo_root, ["remote"], timeout=10.0, check=False)
    if res.returncode != 0:
        return set()
    return {line.strip() for line in res.stdout.splitlines() if line.strip()}


def _resolve_head_hash(repo_root: Path) -> str:
    res = run_git(repo_root, ["rev-parse", "--verify", "HEAD"], timeout=10.0, check=False)
    if res.returncode != 0:
        return ""
    return res.stdout.strip()


def _parse_decorations(raw: str, remote_names: set[str]) -> tuple[list[GitCommitRef], bool]:
    text = raw.strip()
    if not text:
        return [], False
    refs: list[GitCommitRef] = []
    is_head = False
    for token in (part.strip() for part in text.split(",")):
        if not token:
            continue
        if token == "HEAD":
            is_head = True
            refs.append(GitCommitRef(name="HEAD", kind="head"))
            continue
        if token.startswith("HEAD -> "):
            is_head = True
            branch_name = token[len("HEAD -> ") :].strip()
            refs.append(GitCommitRef(name=branch_name or "HEAD", kind="head"))
            continue
        if token.startswith("tag: "):
            tag_name = token[len("tag: ") :].strip()
            if tag_name:
                refs.append(GitCommitRef(name=tag_name, kind="tag"))
            continue
        if any(token == f"{remote}/HEAD" or token.startswith(f"{remote}/") for remote in remote_names):
            refs.append(GitCommitRef(name=token, kind="remote"))
            continue
        refs.append(GitCommitRef(name=token, kind="branch"))
    return refs, is_head


def get_history(workspace_path: Path, limit: int = _DEFAULT_HISTORY_LIMIT, skip: int = 0) -> GitHistoryResponse:
    repo_root = resolve_repo_root(workspace_path)
    if repo_root is None:
        return GitHistoryResponse(commits=[], has_more=False)

    safe_limit = max(1, min(_MAX_HISTORY_LIMIT, int(limit or _DEFAULT_HISTORY_LIMIT)))
    safe_skip = max(0, int(skip or 0))
    head_hash = _resolve_head_hash(repo_root)
    remote_names = _list_remote_names(repo_root)

    args = [
        "log",
        "--all",
        "--topo-order",
        f"--max-count={safe_limit + 1}",
        f"--skip={safe_skip}",
        "--format=%H%x1f%h%x1f%P%x1f%an%x1f%ae%x1f%aI%x1f%D%x1f%s%x1e",
    ]
    output = run_git(repo_root, args, timeout=_HISTORY_TIMEOUT_SECONDS, check=False)
    if output.returncode != 0:
        stderr_lower = output.stderr.lower()
        if "does not have any commits yet" in stderr_lower or "bad default revision" in stderr_lower:
            return GitHistoryResponse(commits=[], has_more=False)
        raise GitCommandError(
            output.stderr.strip() or "Failed to read git history.",
            stdout=output.stdout,
            stderr=output.stderr,
            returncode=output.returncode,
        )

    commits: list[GitHistoryCommit] = []
    for record in output.stdout.split("\x1e"):
        cleaned = record.lstrip("\r\n")
        if not cleaned:
            continue
        fields = cleaned.split("\x1f")
        if len(fields) < 8:
            continue
        commit_hash = fields[0].strip()
        if not commit_hash:
            continue
        short_hash = fields[1].strip() or commit_hash[:7]
        parents = [item for item in fields[2].strip().split(" ") if item]
        author_name = fields[3]
        author_email = fields[4]
        authored_at = fields[5].strip()
        refs, decorated_head = _parse_decorations(fields[6], remote_names)
        subject = fields[7]
        is_head = decorated_head or (bool(head_hash) and commit_hash == head_hash)
        commits.append(
            GitHistoryCommit(
                hash=commit_hash,
                short_hash=short_hash,
                parents=parents,
                subject=subject,
                author_name=author_name,
                author_email=author_email,
                authored_at=authored_at,
                refs=refs,
                is_head=is_head,
            )
        )

    has_more = len(commits) > safe_limit
    if has_more:
        commits = commits[:safe_limit]
    return GitHistoryResponse(commits=commits, has_more=has_more)


def _parse_name_status_z(raw: bytes) -> list[GitCommitFileEntry]:
    if not raw:
        return []
    tokens = [part.decode("utf-8", errors="replace") for part in raw.split(b"\x00")]
    entries: list[GitCommitFileEntry] = []
    index = 0
    total = len(tokens)
    while index < total:
        status_token = tokens[index]
        index += 1
        if not status_token:
            continue
        code = status_token[0]
        if code in {"R", "C"}:
            if index + 1 >= total:
                break
            original_path = tokens[index]
            new_path = tokens[index + 1]
            index += 2
            entries.append(GitCommitFileEntry(path=new_path, original_path=original_path, status=code))
        else:
            if index >= total:
                break
            path = tokens[index]
            index += 1
            entries.append(GitCommitFileEntry(path=path, status=code))
    return entries


def get_commit_detail(workspace_path: Path, commit: str) -> GitCommitDetailResponse:
    repo_root = require_repo_root(workspace_path)
    sha = validate_commit_hash(commit)
    head_hash = _resolve_head_hash(repo_root)
    remote_names = _list_remote_names(repo_root)

    meta_out = run_git(
        repo_root,
        ["show", "--no-patch", "--format=%H%x1f%h%x1f%P%x1f%an%x1f%ae%x1f%aI%x1f%D%x1f%s%x1f%b", sha, "--"],
        timeout=_HISTORY_TIMEOUT_SECONDS,
        check=True,
    )
    fields = meta_out.stdout.split("\x1f")
    if len(fields) < 9:
        raise GitWorkspaceError(f"Could not read commit metadata: {sha}")
    commit_hash = fields[0].strip()
    short_hash = fields[1].strip() or commit_hash[:7]
    parents = [item for item in fields[2].strip().split(" ") if item]
    refs, decorated_head = _parse_decorations(fields[6], remote_names)
    is_head = decorated_head or (bool(head_hash) and commit_hash == head_hash)

    rc, raw_files, raw_err = run_git_raw(
        repo_root,
        ["diff-tree", "--root", "--no-commit-id", "-r", "-M", "--name-status", "-z", "-m", "--first-parent", commit_hash],
        timeout=_HISTORY_TIMEOUT_SECONDS,
    )
    if rc != 0:
        detail = raw_err.decode("utf-8", errors="replace").strip() or "Failed to list commit files."
        raise GitCommandError(detail, stderr=detail, returncode=rc)

    return GitCommitDetailResponse(
        hash=commit_hash,
        short_hash=short_hash,
        parents=parents,
        subject=fields[7],
        body=fields[8].strip(),
        author_name=fields[3],
        author_email=fields[4],
        authored_at=fields[5].strip(),
        refs=refs,
        is_head=is_head,
        files=_parse_name_status_z(raw_files),
    )


def _diff_indicates_binary(patch: str) -> bool:
    for line in patch.splitlines():
        if line.startswith("Binary files ") and line.endswith(" differ"):
            return True
        if line == "GIT binary patch":
            return True
    return False


def get_commit_file_diff(
    workspace_path: Path,
    commit: str,
    rel_path: str,
    original_path: str = "",
) -> GitDiffResponse:
    repo_root = require_repo_root(workspace_path)
    sha = validate_commit_hash(commit)
    normalized, _ = validate_repo_relative_path(repo_root, rel_path)
    path_args = [normalized]
    if original_path.strip():
        normalized_orig, _ = validate_repo_relative_path(repo_root, original_path)
        if normalized_orig != normalized:
            path_args = [normalized_orig, normalized]

    args = [
        "diff-tree",
        "-p",
        "--root",
        "--no-commit-id",
        "--no-color",
        "--no-ext-diff",
        "--unified=5",
        "-M",
        "-m",
        "--first-parent",
        sha,
        "--",
        *path_args,
    ]
    output = run_git(repo_root, args, timeout=_HISTORY_TIMEOUT_SECONDS, check=True)
    patch = output.stdout
    is_binary = _diff_indicates_binary(patch)
    return GitDiffResponse(
        path=normalized,
        scope="commit",
        patch="" if is_binary else patch,
        is_binary=is_binary,
        truncated=output.truncated,
        editable=False,
        not_editable_reason="binary" if is_binary else "readonly_commit",
    )
