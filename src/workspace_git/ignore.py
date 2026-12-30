"""Cross-VCS ignore rule and stop-tracking operations for Git, SVN, and Perforce."""
from __future__ import annotations

import os
from pathlib import Path, PurePosixPath
import tempfile

from .contracts import (
    GitCommandResponse,
    GitIgnoreTarget,
    GitWorkspaceError,
    PerforceConnectionConfig,
)
from .paths import atomic_write_bytes, require_repo_root, validate_repo_relative_path
from .perforce_parser import p4_base_args, parse_ztag_records
from .runner import repo_operation_lock, run_git
from .vcs_detect import run_vcs_command


_IGNORE_SPECIAL_CHARS = set("\\*?[]")
_SVN_LOCAL_TIMEOUT = 25.0
_P4_LOCAL_TIMEOUT = 25.0


def _escape_ignore_segment(segment: str) -> str:
    escaped = "".join(f"\\{ch}" if ch in _IGNORE_SPECIAL_CHARS else ch for ch in segment)
    if escaped.endswith(" "):
        trailing = len(escaped) - len(escaped.rstrip(" "))
        escaped = escaped[:-trailing] + ("\\ " * trailing)
    return escaped


def _escape_ignore_path(normalized_path: str) -> str:
    escaped = "/".join(_escape_ignore_segment(part) for part in normalized_path.split("/"))
    if escaped.startswith(("#", "!")):
        return f"\\{escaped}"
    return escaped


def extract_file_extension(normalized_path: str) -> str:
    """Return lowercase-preserved extension like '.png', or raise if none exists."""
    name = PurePosixPath(normalized_path).name
    if not name or "." not in name:
        raise GitWorkspaceError(f"File does not have an extension to ignore: {normalized_path}")
    # Treat dotfiles without a secondary extension (e.g. '.gitignore', '.env') as extensionless.
    stripped = name.lstrip(".")
    if not stripped or "." not in stripped:
        raise GitWorkspaceError(f"File does not have an extension to ignore: {normalized_path}")
    ext = "." + stripped.rsplit(".", 1)[-1]
    if len(ext) <= 1:
        raise GitWorkspaceError(f"File does not have an extension to ignore: {normalized_path}")
    return ext


def format_ignore_pattern(normalized_path: str, ignore_target: GitIgnoreTarget) -> str:
    if ignore_target == "file":
        return f"/{_escape_ignore_path(normalized_path)}"
    if ignore_target == "folder":
        return f"/{_escape_ignore_path(normalized_path)}/"
    if ignore_target == "extension":
        ext = extract_file_extension(normalized_path)
        return f"*{_escape_ignore_segment(ext)}"
    raise GitWorkspaceError(f"Unsupported ignore target: {ignore_target}")


def _append_ignore_file_entry(ignore_file: Path, pattern: str) -> bool:
    """Append pattern to a line-based ignore file if not already present.

    Returns True if a new line was written, False if the pattern already existed.
    """
    existing_raw = ignore_file.read_bytes() if ignore_file.exists() else b""
    line_ending = "\r\n" if b"\r\n" in existing_raw else "\n"
    existing_text = existing_raw.decode("utf-8", errors="replace")
    normalized_lines = existing_text.replace("\r\n", "\n").split("\n")
    for line in normalized_lines:
        if line == pattern:
            return False

    prefix = existing_text
    if prefix and not prefix.endswith(("\n", "\r")):
        prefix += line_ending
    updated = (prefix + pattern + line_ending).encode("utf-8")
    ignore_file.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_bytes(ignore_file, updated)
    return True


def _validate_ignore_path(repo_root: Path, rel_path: str, ignore_target: GitIgnoreTarget) -> tuple[str, Path]:
    normalized, target = validate_repo_relative_path(repo_root, rel_path)
    if ignore_target == "folder" and target.exists() and not target.is_dir():
        raise GitWorkspaceError(f"Expected a folder path to ignore, got file: {normalized}")
    return normalized, target


def ignore_git_path(
    workspace_path: Path,
    rel_path: str,
    ignore_target: GitIgnoreTarget,
) -> GitCommandResponse:
    from .service import get_status

    repo_root = require_repo_root(workspace_path)
    normalized, _ = _validate_ignore_path(repo_root, rel_path, ignore_target)
    pattern = format_ignore_pattern(normalized, ignore_target)

    with repo_operation_lock(repo_root):
        ignore_file = repo_root / ".gitignore"
        added = _append_ignore_file_entry(ignore_file, pattern)
        tracked_note = ""
        if ignore_target in {"file", "folder"}:
            tracked = run_git(repo_root, ["ls-files", "--", normalized], check=False)
            if tracked.returncode == 0 and tracked.stdout.strip():
                tracked_note = " (already tracked files remain tracked until stopped)"
        status = get_status(workspace_path)

    if added:
        summary = f"Added '{pattern}' to .gitignore.{tracked_note}"
    else:
        summary = f"Pattern '{pattern}' is already in .gitignore.{tracked_note}"
    return GitCommandResponse(ok=True, action="ignore", summary=summary, status=status)


def untrack_git_file(workspace_path: Path, rel_path: str) -> GitCommandResponse:
    from .service import get_status

    repo_root = require_repo_root(workspace_path)
    normalized, _ = validate_repo_relative_path(repo_root, rel_path)
    with repo_operation_lock(repo_root):
        tracked = run_git(repo_root, ["ls-files", "--error-unmatch", "--", normalized], check=False)
        if tracked.returncode != 0:
            raise GitWorkspaceError(f"File is not tracked by Git: {normalized}")
        output = run_git(repo_root, ["rm", "--cached", "--force", "--", normalized])
        status = get_status(workspace_path)
    return GitCommandResponse(
        ok=True,
        action="untrack",
        summary=f"Stopped tracking '{normalized}' (kept local file).",
        stdout=output.stdout,
        stderr=output.stderr,
        status=status,
    )


def _svn_write_dir_ignore_prop(
    wc_root: Path,
    prop_name: str,
    dir_target: str,
    entry: str,
) -> tuple[bool, str, str]:
    current = run_vcs_command(
        "svn",
        wc_root,
        ["propget", prop_name, "--non-interactive", "--", dir_target],
        timeout=_SVN_LOCAL_TIMEOUT,
        check=False,
    )
    lines = [
        line.strip()
        for line in current.stdout.replace("\r\n", "\n").split("\n")
        if line.strip()
    ]
    if entry in lines:
        return False, "", ""
    lines.append(entry)
    fd, tmp_prop = tempfile.mkstemp(prefix=".svn-ignore-", suffix=".txt", dir=str(wc_root))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write("\n".join(lines) + "\n")
        output = run_vcs_command(
            "svn",
            wc_root,
            ["propset", prop_name, "-F", tmp_prop, "--non-interactive", "--", dir_target],
            timeout=_SVN_LOCAL_TIMEOUT,
            check=True,
        )
    finally:
        try:
            os.unlink(tmp_prop)
        except OSError:
            pass
    return True, output.stdout, output.stderr


def ignore_svn_path(
    workspace_path: Path,
    rel_path: str,
    ignore_target: GitIgnoreTarget,
) -> GitCommandResponse:
    from .svn_service import _require_svn_info, get_svn_status

    wc_root, _ = _require_svn_info(workspace_path)
    normalized, _ = _validate_ignore_path(wc_root, rel_path, ignore_target)

    with repo_operation_lock(wc_root):
        if ignore_target == "extension":
            ext = extract_file_extension(normalized)
            pattern = f"*{ext}"
            added, stdout, stderr = _svn_write_dir_ignore_prop(wc_root, "svn:global-ignores", ".", pattern)
            prop_desc = "svn:global-ignores"
        else:
            posix = PurePosixPath(normalized)
            parent_rel = posix.parent.as_posix()
            dir_target = "." if parent_rel in {"", "."} else parent_rel
            entry_name = posix.name
            if dir_target != ".":
                parent_info = run_vcs_command(
                    "svn",
                    wc_root,
                    ["info", "--non-interactive", "--", dir_target],
                    timeout=_SVN_LOCAL_TIMEOUT,
                    check=False,
                )
                if parent_info.returncode != 0:
                    raise GitWorkspaceError(
                        f"SVN parent folder '{dir_target}' is not under version control; ignore that folder instead."
                    )
            added, stdout, stderr = _svn_write_dir_ignore_prop(wc_root, "svn:ignore", dir_target, entry_name)
            pattern = entry_name
            prop_desc = f"svn:ignore on '{dir_target}'"
        status = get_svn_status(workspace_path)

    summary = (
        f"Added '{pattern}' to {prop_desc}."
        if added
        else f"Pattern '{pattern}' is already in {prop_desc}."
    )
    return GitCommandResponse(
        ok=True, action="ignore", summary=summary, stdout=stdout, stderr=stderr, status=status
    )


def untrack_svn_file(workspace_path: Path, rel_path: str) -> GitCommandResponse:
    from .svn_service import _require_svn_info, get_svn_status

    wc_root, _ = _require_svn_info(workspace_path)
    normalized, _ = validate_repo_relative_path(wc_root, rel_path)
    with repo_operation_lock(wc_root):
        current = get_svn_status(workspace_path)
        matching = next((entry for entry in current.entries if entry.path == normalized), None)
        if matching is not None and matching.untracked:
            raise GitWorkspaceError(f"File is not tracked by SVN: {normalized}")
        if matching is not None and matching.index_status == "A":
            output = run_vcs_command(
                "svn",
                wc_root,
                ["revert", "--non-interactive", "--", normalized],
                timeout=_SVN_LOCAL_TIMEOUT,
                check=True,
            )
        else:
            output = run_vcs_command(
                "svn",
                wc_root,
                ["delete", "--keep-local", "--non-interactive", "--", normalized],
                timeout=_SVN_LOCAL_TIMEOUT,
                check=True,
            )
        status = get_svn_status(workspace_path)
    return GitCommandResponse(
        ok=True,
        action="untrack",
        summary=f"Stopped tracking '{normalized}' in SVN (kept local file).",
        stdout=output.stdout,
        stderr=output.stderr,
        status=status,
    )


def _resolve_p4ignore_filename(client_root: Path) -> str:
    raw = str(os.environ.get("P4IGNORE") or "").strip()
    if not raw:
        p4config = client_root / ".p4config"
        if p4config.is_file():
            try:
                for line in p4config.read_text(encoding="utf-8", errors="replace").splitlines():
                    cleaned = line.strip()
                    if cleaned.startswith("P4IGNORE="):
                        raw = cleaned.split("=", 1)[1].strip()
                        break
            except OSError:
                pass
    if raw:
        # P4IGNORE may list multiple filenames separated by ';' (Windows) or ':' (POSIX).
        first = raw.split(";" if ";" in raw else ":", 1)[0].strip()
        if first and "/" not in first and "\\" not in first and first not in {".", ".."}:
            return first
    return ".p4ignore"


def ignore_perforce_path(
    workspace_path: Path,
    rel_path: str,
    ignore_target: GitIgnoreTarget,
    p4_config: PerforceConnectionConfig | None = None,
) -> GitCommandResponse:
    from .perforce_service import _require_p4_info, get_perforce_status

    client_root, _ = _require_p4_info(workspace_path, p4_config)
    normalized, _ = _validate_ignore_path(client_root, rel_path, ignore_target)
    pattern = format_ignore_pattern(normalized, ignore_target)
    ignore_name = _resolve_p4ignore_filename(client_root)

    with repo_operation_lock(client_root):
        added = _append_ignore_file_entry(client_root / ignore_name, pattern)
        status = get_perforce_status(workspace_path, p4_config)

    summary = (
        f"Added '{pattern}' to {ignore_name}."
        if added
        else f"Pattern '{pattern}' is already in {ignore_name}."
    )
    return GitCommandResponse(ok=True, action="ignore", summary=summary, status=status)


def untrack_perforce_file(
    workspace_path: Path,
    rel_path: str,
    p4_config: PerforceConnectionConfig | None = None,
) -> GitCommandResponse:
    from .perforce_service import _require_p4_info, get_perforce_status

    client_root, _ = _require_p4_info(workspace_path, p4_config)
    normalized, target = validate_repo_relative_path(client_root, rel_path)
    base = p4_base_args(p4_config)
    with repo_operation_lock(client_root):
        opened_out = run_vcs_command(
            "p4",
            client_root,
            [*base, "-ztag", "opened", str(target)],
            timeout=_P4_LOCAL_TIMEOUT,
            check=False,
        )
        opened_action = ""
        if opened_out.returncode == 0 and opened_out.stdout.strip():
            records = parse_ztag_records(opened_out.stdout)
            if records:
                opened_action = records[0].get("action", "").strip().lower()

        if opened_action == "add":
            output = run_vcs_command(
                "p4",
                client_root,
                [*base, "revert", "-k", str(target)],
                timeout=_P4_LOCAL_TIMEOUT,
                check=True,
            )
        else:
            if opened_action:
                run_vcs_command(
                    "p4",
                    client_root,
                    [*base, "revert", "-k", str(target)],
                    timeout=_P4_LOCAL_TIMEOUT,
                    check=True,
                )
            output = run_vcs_command(
                "p4",
                client_root,
                [*base, "delete", "-k", str(target)],
                timeout=_P4_LOCAL_TIMEOUT,
                check=True,
            )
        status = get_perforce_status(workspace_path, p4_config)
    return GitCommandResponse(
        ok=True,
        action="untrack",
        summary=f"Stopped tracking '{normalized}' in Perforce (kept local file).",
        stdout=output.stdout,
        stderr=output.stderr,
        status=status,
    )
