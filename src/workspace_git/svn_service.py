from __future__ import annotations

import os
from pathlib import Path
import re
import shutil
import tempfile
import xml.etree.ElementTree as ET

from .contracts import (
    GitCommandError,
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
)
from .files import read_repo_file, write_repo_file
from .paths import check_editable, validate_repo_relative_path
from .runner import MAX_GIT_OUTPUT_BYTES, repo_operation_lock
from .status_parser import build_untracked_unified_diff, is_binary_bytes
from .vcs_detect import run_vcs_command


_SVN_REV_RE = re.compile(r"^r?(\d+)$", re.IGNORECASE)
_SVN_NETWORK_TIMEOUT = 90.0
_SVN_LOCAL_TIMEOUT = 25.0


def _svn_available() -> bool:
    return shutil.which("svn") is not None


def _parse_svn_revision(commit: str) -> str:
    cleaned = str(commit or "").strip()
    match = _SVN_REV_RE.fullmatch(cleaned)
    if not match:
        raise GitWorkspaceError(f"Invalid SVN revision: {commit}")
    return match.group(1)


def _read_svn_info(workspace_path: Path) -> dict[str, str] | None:
    if not _svn_available():
        return None
    output = run_vcs_command(
        "svn",
        workspace_path,
        ["info", "--xml", "--non-interactive"],
        timeout=15.0,
        check=False,
    )
    if output.returncode != 0 or not output.stdout.strip():
        return None
    try:
        root = ET.fromstring(output.stdout)
    except ET.ParseError:
        return None
    entry = root.find("entry")
    if entry is None:
        return None
    wcroot = (entry.findtext("wc-info/wcroot-abspath") or "").strip()
    url = (entry.findtext("url") or "").strip()
    rel_url = (entry.findtext("relative-url") or "").strip()
    repo_root_url = (entry.findtext("repository/root") or "").strip()
    revision = (entry.attrib.get("revision") or "").strip()
    return {
        "wcroot": wcroot or str(workspace_path.resolve()),
        "url": url,
        "relative_url": rel_url,
        "repo_root_url": repo_root_url,
        "revision": revision,
    }


def _require_svn_info(workspace_path: Path) -> tuple[Path, dict[str, str]]:
    if not _svn_available():
        raise GitWorkspaceError("SVN CLI (svn) is not installed or not in PATH.")
    info = _read_svn_info(workspace_path)
    if info is None:
        raise GitWorkspaceError("Current workspace directory is not an SVN working copy.")
    return Path(info["wcroot"]).resolve(), info


def _branch_label_from_info(info: dict[str, str]) -> str:
    rel_url = info.get("relative_url", "")
    if rel_url.startswith("^/"):
        cleaned = rel_url[2:].strip("/")
        if cleaned:
            return cleaned
    url = info.get("url", "").rstrip("/")
    if url:
        return url.rsplit("/", 1)[-1]
    return "SVN"


def _status_item_to_code(item: str) -> tuple[str, bool, bool, bool]:
    if item == "modified":
        return "M", True, False, False
    if item == "added":
        return "A", True, False, False
    if item in {"deleted", "missing"}:
        return "D", True, False, False
    if item == "replaced":
        return "R", True, False, False
    if item == "conflicted":
        return "U", False, False, True
    if item == "unversioned":
        return "?", False, True, False
    return "", False, False, False


def _to_repo_relative(wc_root: Path, raw_path: str) -> str:
    candidate = Path(raw_path)
    resolved = candidate.resolve(strict=False) if candidate.is_absolute() else (wc_root / candidate).resolve(strict=False)
    try:
        rel = resolved.relative_to(wc_root)
        return rel.as_posix()
    except ValueError:
        return raw_path.replace("\\", "/").lstrip("./")


def get_svn_status(workspace_path: Path) -> GitStatusResponse:
    if not _svn_available():
        return GitStatusResponse(
            vcs="svn",
            is_repo=False,
            workspace_path=str(workspace_path),
            cli_available=False,
            unavailable_reason="svn_not_installed",
        )

    info = _read_svn_info(workspace_path)
    if info is None:
        return GitStatusResponse(
            vcs="svn",
            is_repo=False,
            workspace_path=str(workspace_path),
            cli_available=True,
            unavailable_reason="not_svn_repo",
        )

    wc_root = Path(info["wcroot"]).resolve()
    output = run_vcs_command(
        "svn",
        wc_root,
        ["status", "--xml", "--non-interactive"],
        timeout=_SVN_LOCAL_TIMEOUT,
        check=True,
    )
    entries: list[GitStatusEntry] = []
    try:
        xml_root = ET.fromstring(output.stdout)
    except ET.ParseError as exc:
        raise GitCommandError(f"Failed to parse svn status XML: {exc}") from exc

    for entry_el in xml_root.findall(".//entry"):
        raw_path = entry_el.attrib.get("path", "")
        wc_status = entry_el.find("wc-status")
        if not raw_path or wc_status is None:
            continue
        item = wc_status.attrib.get("item", "")
        code, committable, untracked, conflicted = _status_item_to_code(item)
        if not code:
            continue
        rel_path = _to_repo_relative(wc_root, raw_path)
        if not rel_path or rel_path == ".":
            continue
        entries.append(
            GitStatusEntry(
                path=rel_path,
                index_status=code if committable else "",
                worktree_status=code if (untracked or conflicted) else "",
                staged=committable,
                unstaged=False,
                untracked=untracked,
                conflicted=conflicted,
            )
        )

    entries.sort(key=lambda item: item.path)
    rev = info.get("revision", "")
    return GitStatusResponse(
        vcs="svn",
        is_repo=True,
        workspace_path=str(workspace_path),
        repo_root=str(wc_root),
        branch=_branch_label_from_info(info),
        upstream=info.get("url", ""),
        remote_name=f"r{rev}" if rev else "",
        remote_url=info.get("url", ""),
        has_commits=bool(rev and rev != "0"),
        entries=entries,
        cli_available=True,
    )


def _diff_indicates_binary(patch: str) -> bool:
    for line in patch.splitlines():
        if line.startswith("Cannot display: file marked as a binary type"):
            return True
        if line.startswith("Binary files ") and line.endswith(" differ"):
            return True
    return False


def get_svn_diff(workspace_path: Path, rel_path: str, scope: GitDiffScope) -> GitDiffResponse:
    wc_root, _ = _require_svn_info(workspace_path)
    normalized, target = validate_repo_relative_path(wc_root, rel_path)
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

    output = run_vcs_command(
        "svn",
        wc_root,
        ["diff", "--non-interactive", "--", normalized],
        timeout=_SVN_LOCAL_TIMEOUT,
        check=True,
    )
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


def _split_commit_message(msg: str) -> tuple[str, str]:
    lines = msg.replace("\r\n", "\n").split("\n")
    subject = lines[0].strip() if lines else ""
    body = "\n".join(lines[1:]).strip() if len(lines) > 1 else ""
    return subject or "(no commit message)", body


def get_svn_history(workspace_path: Path, limit: int = 80, skip: int = 0) -> GitHistoryResponse:
    if not _svn_available():
        return GitHistoryResponse(commits=[], has_more=False)
    info = _read_svn_info(workspace_path)
    if info is None:
        return GitHistoryResponse(commits=[], has_more=False)
    wc_root = Path(info["wcroot"]).resolve()
    safe_limit = max(1, min(200, int(limit or 80)))
    safe_skip = max(0, int(skip or 0))
    fetch_count = safe_skip + safe_limit + 1

    output = run_vcs_command(
        "svn",
        wc_root,
        ["log", "--xml", "--non-interactive", "-l", str(fetch_count)],
        timeout=_SVN_NETWORK_TIMEOUT,
        check=False,
    )
    if output.returncode != 0 or not output.stdout.strip():
        return GitHistoryResponse(commits=[], has_more=False)

    try:
        xml_root = ET.fromstring(output.stdout)
    except ET.ParseError:
        return GitHistoryResponse(commits=[], has_more=False)

    raw_entries = xml_root.findall("logentry")
    sliced = raw_entries[safe_skip : safe_skip + safe_limit + 1]
    has_more = len(sliced) > safe_limit
    page = sliced[:safe_limit]
    current_rev = info.get("revision", "")
    branch_label = _branch_label_from_info(info)

    commits: list[GitHistoryCommit] = []
    for idx, entry in enumerate(page):
        rev = (entry.attrib.get("revision") or "").strip()
        if not rev:
            continue
        author = (entry.findtext("author") or "").strip()
        date = (entry.findtext("date") or "").strip()
        msg = entry.findtext("msg") or ""
        subject, _ = _split_commit_message(msg)
        is_head = bool(current_rev and rev == current_rev)
        refs = [GitCommitRef(name=branch_label, kind="head")] if is_head else []
        parent_hashes: list[str] = []
        if idx + 1 < len(page):
            next_rev = (page[idx + 1].attrib.get("revision") or "").strip()
            if next_rev:
                parent_hashes.append(f"r{next_rev}")
        elif has_more and len(sliced) > safe_limit:
            next_rev = (sliced[safe_limit].attrib.get("revision") or "").strip()
            if next_rev:
                parent_hashes.append(f"r{next_rev}")
        commits.append(
            GitHistoryCommit(
                hash=f"r{rev}",
                short_hash=f"r{rev}",
                parents=parent_hashes,
                subject=subject,
                author_name=author,
                authored_at=date,
                refs=refs,
                is_head=is_head,
            )
        )
    return GitHistoryResponse(commits=commits, has_more=has_more)


def _strip_svn_relative_prefix(repo_path: str, relative_url: str) -> str:
    cleaned = repo_path.strip()
    prefix = relative_url[1:].rstrip("/") if relative_url.startswith("^/") else ""
    if prefix and cleaned.startswith(f"{prefix}/"):
        return cleaned[len(prefix) + 1 :]
    return cleaned.lstrip("/")


def get_svn_commit_detail(workspace_path: Path, commit: str) -> GitCommitDetailResponse:
    wc_root, info = _require_svn_info(workspace_path)
    rev = _parse_svn_revision(commit)
    output = run_vcs_command(
        "svn",
        wc_root,
        ["log", "--xml", "-v", "--non-interactive", "-r", rev],
        timeout=_SVN_NETWORK_TIMEOUT,
        check=True,
    )
    try:
        xml_root = ET.fromstring(output.stdout)
    except ET.ParseError as exc:
        raise GitCommandError(f"Failed to parse svn log XML: {exc}") from exc

    entry = xml_root.find("logentry")
    if entry is None:
        raise GitWorkspaceError(f"SVN revision not found: r{rev}")
    author = (entry.findtext("author") or "").strip()
    date = (entry.findtext("date") or "").strip()
    subject, body = _split_commit_message(entry.findtext("msg") or "")
    rel_url = info.get("relative_url", "")

    files: list[GitCommitFileEntry] = []
    for path_el in entry.findall("paths/path"):
        kind = path_el.attrib.get("kind", "")
        if kind == "dir":
            continue
        action = (path_el.attrib.get("action") or "M").strip().upper()[:1]
        raw_path = (path_el.text or "").strip()
        if not raw_path:
            continue
        rel_path = _strip_svn_relative_prefix(raw_path, rel_url)
        copyfrom = path_el.attrib.get("copyfrom-path")
        orig = _strip_svn_relative_prefix(copyfrom, rel_url) if copyfrom else None
        files.append(GitCommitFileEntry(path=rel_path, original_path=orig, status=action or "M"))

    current_rev = info.get("revision", "")
    is_head = bool(current_rev and rev == current_rev)
    refs = [GitCommitRef(name=_branch_label_from_info(info), kind="head")] if is_head else []
    return GitCommitDetailResponse(
        hash=f"r{rev}",
        short_hash=f"r{rev}",
        parents=[],
        subject=subject,
        body=body,
        author_name=author,
        authored_at=date,
        refs=refs,
        is_head=is_head,
        files=files,
    )


def get_svn_commit_diff(workspace_path: Path, commit: str, rel_path: str) -> GitDiffResponse:
    wc_root, _ = _require_svn_info(workspace_path)
    rev = _parse_svn_revision(commit)
    normalized, _ = validate_repo_relative_path(wc_root, rel_path)
    output = run_vcs_command(
        "svn",
        wc_root,
        ["diff", "-c", rev, "--non-interactive", "--", normalized],
        timeout=_SVN_NETWORK_TIMEOUT,
        check=True,
    )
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


def svn_add_files(workspace_path: Path, paths: list[str], *, all_files: bool = False) -> GitCommandResponse:
    wc_root, _ = _require_svn_info(workspace_path)
    with repo_operation_lock(wc_root):
        if all_files:
            current = get_svn_status(workspace_path)
            targets = [entry.path for entry in current.entries if entry.untracked]
            if not targets:
                return GitCommandResponse(ok=True, action="stage", summary="No untracked files to add.", status=current)
        else:
            targets = [validate_repo_relative_path(wc_root, item)[0] for item in paths]
            if not targets:
                raise GitWorkspaceError("Select at least one file to add.")
        output = run_vcs_command(
            "svn",
            wc_root,
            ["add", "--parents", "--non-interactive", "--", *targets],
            timeout=_SVN_LOCAL_TIMEOUT,
            check=True,
        )
        status = get_svn_status(workspace_path)
    return GitCommandResponse(
        ok=True,
        action="stage",
        summary=f"Added {len(targets)} file(s) to SVN.",
        stdout=output.stdout,
        stderr=output.stderr,
        status=status,
    )


def svn_revert_file(workspace_path: Path, rel_path: str, scope: GitDiffScope) -> GitCommandResponse:
    wc_root, _ = _require_svn_info(workspace_path)
    normalized, target = validate_repo_relative_path(wc_root, rel_path)
    with repo_operation_lock(wc_root):
        if scope == "untracked":
            if target.is_dir() and not target.is_symlink():
                shutil.rmtree(target)
            elif target.exists() or target.is_symlink():
                target.unlink()
            status = get_svn_status(workspace_path)
            return GitCommandResponse(
                ok=True, action="discard", summary=f"Deleted unversioned file: {normalized}", status=status
            )
        output = run_vcs_command(
            "svn",
            wc_root,
            ["revert", "--non-interactive", "--", normalized],
            timeout=_SVN_LOCAL_TIMEOUT,
            check=True,
        )
        status = get_svn_status(workspace_path)
    return GitCommandResponse(
        ok=True,
        action="discard",
        summary=f"Reverted SVN changes: {normalized}",
        stdout=output.stdout,
        stderr=output.stderr,
        status=status,
    )


def svn_commit_changes(workspace_path: Path, message: str) -> GitCommandResponse:
    wc_root, _ = _require_svn_info(workspace_path)
    cleaned = str(message or "").strip()
    if not cleaned:
        raise GitWorkspaceError("Commit message is required.")
    with repo_operation_lock(wc_root):
        fd, tmp_msg = tempfile.mkstemp(prefix=".svn-msg-", suffix=".txt", dir=str(wc_root))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(cleaned + "\n")
            output = run_vcs_command(
                "svn",
                wc_root,
                ["commit", "--non-interactive", "--encoding", "UTF-8", "-F", tmp_msg],
                timeout=_SVN_NETWORK_TIMEOUT,
                check=True,
            )
        finally:
            try:
                os.unlink(tmp_msg)
            except OSError:
                pass
        status = get_svn_status(workspace_path)
    return GitCommandResponse(
        ok=True,
        action="commit",
        summary="Committed changes to SVN.",
        stdout=output.stdout,
        stderr=output.stderr,
        status=status,
    )


def svn_update(workspace_path: Path) -> GitCommandResponse:
    wc_root, _ = _require_svn_info(workspace_path)
    with repo_operation_lock(wc_root):
        output = run_vcs_command(
            "svn",
            wc_root,
            ["update", "--non-interactive"],
            timeout=_SVN_NETWORK_TIMEOUT,
            check=True,
        )
        status = get_svn_status(workspace_path)
    return GitCommandResponse(
        ok=True,
        action="pull",
        summary="Updated SVN working copy.",
        stdout=output.stdout,
        stderr=output.stderr,
        status=status,
    )


def read_svn_file(workspace_path: Path, rel_path: str):
    wc_root, _ = _require_svn_info(workspace_path)
    return read_repo_file(workspace_path, rel_path, repo_root=wc_root)


def write_svn_file(workspace_path: Path, rel_path: str, content: str, expected_sha256: str):
    wc_root, _ = _require_svn_info(workspace_path)
    return write_repo_file(workspace_path, rel_path, content, expected_sha256, repo_root=wc_root)
