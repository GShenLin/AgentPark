"""Git-backed workspace snapshot and diff helpers for WorkPersisted."""
from __future__ import annotations

from dataclasses import dataclass
import os
import subprocess
from typing import Callable


GIT_TIMEOUT_SECONDS = 5.0


@dataclass(frozen=True)
class GitStatusRecord:
    xy: str
    fingerprint: object

    def matches(self, other: GitStatusRecord) -> bool:
        return self.xy == other.xy and self.fingerprint.matches(other.fingerprint)


def run_git(working_path: str, args: list[str]) -> subprocess.CompletedProcess[bytes] | None:
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        return subprocess.run(
            ["git", "-c", "core.quotepath=false", "-C", working_path, *args],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=GIT_TIMEOUT_SECONDS,
            creationflags=creationflags,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None


def capture_git_state(
    working_path: str,
    *,
    fingerprint_path: Callable[[str, list[int]], object],
    max_hash_total_bytes: int,
    normalize_rel_path: Callable[[str], str],
) -> tuple[str, str | None, dict[str, GitStatusRecord]] | None:
    top = run_git(working_path, ["rev-parse", "--show-toplevel"])
    if top is None or top.returncode != 0:
        return None
    repo_root = top.stdout.decode("utf-8", errors="replace").strip()
    if not repo_root:
        return None
    repo_root = os.path.abspath(repo_root)

    head_proc = run_git(working_path, ["rev-parse", "--verify", "HEAD"])
    head_oid: str | None = None
    if head_proc is not None and head_proc.returncode == 0:
        head_oid = head_proc.stdout.decode("utf-8", errors="replace").strip() or None

    status_proc = run_git(working_path, ["status", "--porcelain=v1", "-z", "-uall", "--", "."])
    if status_proc is None or status_proc.returncode != 0:
        return None

    hash_budget = [max_hash_total_bytes]
    entries: dict[str, GitStatusRecord] = {}
    for xy, repo_rel in parse_git_status_z(status_proc.stdout, normalize_rel_path):
        abs_path = os.path.join(repo_root, repo_rel.replace("/", os.sep))
        entries[repo_rel] = GitStatusRecord(
            xy=xy,
            fingerprint=fingerprint_path(abs_path, hash_budget),
        )
    return repo_root, head_oid, entries


def diff_git_states(
    *,
    working_path: str,
    repo_root: str,
    before_head_oid: str | None,
    after_head_oid: str | None,
    before_entries: dict[str, GitStatusRecord],
    after_entries: dict[str, GitStatusRecord],
    normalize_rel_path: Callable[[str], str],
) -> list[tuple[str, str]]:
    changes_by_repo_path: dict[str, str] = {}

    if before_head_oid != after_head_oid and after_head_oid:
        if before_head_oid:
            diff_proc = run_git(
                working_path,
                ["diff", "--name-status", "-z", before_head_oid, after_head_oid, "--", "."],
            )
        else:
            diff_proc = run_git(
                working_path,
                ["diff-tree", "--no-commit-id", "--name-status", "-r", "--root", "-z", after_head_oid, "--", "."],
            )
        if diff_proc is not None and diff_proc.returncode == 0:
            for status, repo_rel in parse_git_name_status_z(diff_proc.stdout, normalize_rel_path):
                changes_by_repo_path[repo_rel] = status

    for repo_rel, after_rec in after_entries.items():
        before_rec = before_entries.get(repo_rel)
        if before_rec is None or not before_rec.matches(after_rec):
            changes_by_repo_path[repo_rel] = _git_xy_to_status(after_rec.xy)

    for repo_rel, before_rec in before_entries.items():
        if repo_rel in after_entries or repo_rel in changes_by_repo_path:
            continue
        abs_path = os.path.join(repo_root, repo_rel.replace("/", os.sep))
        if before_rec.xy == "??" and not os.path.exists(abs_path):
            changes_by_repo_path[repo_rel] = "D"
        elif "D" in before_rec.xy and os.path.exists(abs_path):
            changes_by_repo_path[repo_rel] = "A"
        else:
            changes_by_repo_path[repo_rel] = "M"

    output = [
        (status, _to_working_relative(repo_root, working_path, repo_rel, normalize_rel_path))
        for repo_rel, status in changes_by_repo_path.items()
    ]
    output.sort(key=lambda item: item[1])
    return output


def parse_git_status_z(raw: bytes, normalize_rel_path: Callable[[str], str]) -> list[tuple[str, str]]:
    if not raw:
        return []
    tokens = raw.split(b"\x00")
    records: list[tuple[str, str]] = []
    index = 0
    while index < len(tokens):
        token = tokens[index]
        index += 1
        if len(token) < 4:
            continue
        xy = token[:2].decode("ascii", errors="replace")
        path_text = token[3:].decode("utf-8", errors="replace")
        if path_text:
            records.append((xy, normalize_rel_path(path_text)))
        if "R" in xy or "C" in xy:
            index += 1
    return records


def parse_git_name_status_z(raw: bytes, normalize_rel_path: Callable[[str], str]) -> list[tuple[str, str]]:
    if not raw:
        return []
    tokens = [item for item in raw.split(b"\x00") if item]
    records: list[tuple[str, str]] = []
    index = 0
    while index < len(tokens):
        status_token = tokens[index].decode("ascii", errors="replace")
        index += 1
        if not status_token or index >= len(tokens):
            break
        code = status_token[0].upper()
        if code in {"R", "C"}:
            if index + 1 >= len(tokens):
                break
            new_path = tokens[index + 1].decode("utf-8", errors="replace")
            index += 2
            records.append(("R" if code == "R" else "A", normalize_rel_path(new_path)))
        else:
            path_text = tokens[index].decode("utf-8", errors="replace")
            index += 1
            mapped = code if code in {"A", "M", "D"} else "M"
            records.append((mapped, normalize_rel_path(path_text)))
    return records


def _git_xy_to_status(xy: str) -> str:
    if xy == "??":
        return "A"
    if "D" in xy:
        return "D"
    if "R" in xy:
        return "R"
    if "A" in xy:
        return "A"
    return "M"


def _to_working_relative(
    repo_root: str,
    working_path: str,
    repo_rel: str,
    normalize_rel_path: Callable[[str], str],
) -> str:
    abs_path = os.path.join(repo_root, repo_rel.replace("/", os.sep))
    try:
        rel = os.path.relpath(abs_path, working_path)
    except ValueError:
        rel = repo_rel
    return normalize_rel_path(rel)
