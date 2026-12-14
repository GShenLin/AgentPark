"""Validated GitHub repository cloning into a new child directory."""
from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import re
import shutil
import stat
import sys
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, field_validator

from src.workspace_directories import validate_single_directory_name

from .contracts import GitCommandError, GitWorkspaceError
from .runner import run_git


_GITHUB_HOSTS = frozenset({"github.com", "www.github.com"})
_GITHUB_OWNER_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9._-]{0,98}[A-Za-z0-9])?$")
_GITHUB_REPO_RE = re.compile(r"^[A-Za-z0-9._-]{1,100}$")
_SCP_GITHUB_RE = re.compile(r"^git@github\.com:([^/\s]+)/([^/\s]+)$", re.IGNORECASE)
_CLONE_TIMEOUT_SECONDS = 180.0
_INVALID_URL_MESSAGE = "请输入有效的 GitHub 仓库地址，例如 https://github.com/owner/repo 或 git@github.com:owner/repo.git"


@dataclass(frozen=True)
class ParsedGithubRepository:
    owner: str
    repo: str
    clone_url: str


def _validate_owner_repo(owner: str, raw_repo: str) -> tuple[str, str]:
    repo = raw_repo[:-4] if raw_repo.lower().endswith(".git") else raw_repo
    if not owner or owner in {".", ".."} or not _GITHUB_OWNER_RE.fullmatch(owner):
        raise GitWorkspaceError(_INVALID_URL_MESSAGE)
    if not repo or repo in {".", ".."} or not _GITHUB_REPO_RE.fullmatch(repo):
        raise GitWorkspaceError(_INVALID_URL_MESSAGE)
    return owner, repo


def parse_github_repository_url(raw_url: str) -> ParsedGithubRepository:
    candidate = str(raw_url or "").strip()
    if not candidate or candidate.startswith("-") or any(ch.isspace() or ord(ch) < 32 for ch in candidate):
        raise GitWorkspaceError(_INVALID_URL_MESSAGE)

    scp_match = _SCP_GITHUB_RE.fullmatch(candidate)
    if scp_match:
        owner, repo = _validate_owner_repo(scp_match.group(1), scp_match.group(2))
        return ParsedGithubRepository(
            owner=owner,
            repo=repo,
            clone_url=f"git@github.com:{owner}/{repo}.git",
        )

    normalized_input = candidate
    lower = candidate.lower()
    if lower.startswith(("github.com/", "www.github.com/")):
        normalized_input = f"https://{candidate}"

    parsed = urlsplit(normalized_input)
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    if host not in _GITHUB_HOSTS or parsed.query or parsed.fragment or parsed.port is not None:
        raise GitWorkspaceError(_INVALID_URL_MESSAGE)

    if scheme in {"http", "https"}:
        if parsed.username is not None or parsed.password is not None:
            raise GitWorkspaceError(_INVALID_URL_MESSAGE)
    elif scheme == "ssh":
        if parsed.username != "git" or parsed.password is not None:
            raise GitWorkspaceError(_INVALID_URL_MESSAGE)
    else:
        raise GitWorkspaceError(_INVALID_URL_MESSAGE)

    raw_path = parsed.path[:-1] if parsed.path.endswith("/") else parsed.path
    if not raw_path.startswith("/"):
        raise GitWorkspaceError(_INVALID_URL_MESSAGE)
    segments = raw_path[1:].split("/")
    if len(segments) != 2 or any(not part for part in segments):
        raise GitWorkspaceError(_INVALID_URL_MESSAGE)
    owner, repo = _validate_owner_repo(segments[0], segments[1])
    if scheme == "ssh":
        clone_url = f"ssh://git@github.com/{owner}/{repo}.git"
    else:
        clone_url = f"https://github.com/{owner}/{repo}.git"
    return ParsedGithubRepository(owner=owner, repo=repo, clone_url=clone_url)


class CloneGithubRepositoryRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    repository_url: str
    parent_path: str
    folder_name: str

    @field_validator("repository_url")
    @classmethod
    def valid_github_url(cls, value: str) -> str:
        return parse_github_repository_url(value).clone_url

    @field_validator("parent_path")
    @classmethod
    def nonempty_parent(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("父目录不能为空")
        return value

    @field_validator("folder_name")
    @classmethod
    def valid_folder_name(cls, value: str) -> str:
        return validate_single_directory_name(value)


class ClonedGithubRepository(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    path: str
    name: str
    repository_url: str


def _remove_partial_clone_dir(target: Path) -> None:
    if not target.exists() and not target.is_symlink():
        return

    def _make_writable_and_retry(func, path, _exc_info):
        try:
            os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
            func(path)
        except OSError:
            pass

    if target.is_symlink() or target.is_file():
        target.unlink(missing_ok=True)
    elif sys.version_info >= (3, 12):
        shutil.rmtree(target, onexc=_make_writable_and_retry)
    else:
        shutil.rmtree(target, onerror=_make_writable_and_retry)


def clone_github_repository(
    request: CloneGithubRepositoryRequest,
    *,
    timeout: float = _CLONE_TIMEOUT_SECONDS,
) -> ClonedGithubRepository:
    parsed = parse_github_repository_url(request.repository_url)
    if not os.path.isabs(request.parent_path):
        raise GitWorkspaceError("父目录必须是目标设备上的绝对路径")

    parent = Path(request.parent_path)
    if not parent.is_dir():
        raise NotADirectoryError(f"父目录不存在或不是文件夹：{parent}")

    target = parent / request.folder_name
    if target.exists() or target.is_symlink():
        raise FileExistsError(f"同名文件或文件夹已存在：{target}")

    try:
        run_git(parent, ["clone", "--", parsed.clone_url, str(target)], timeout=timeout)
    except (GitCommandError, GitWorkspaceError):
        _remove_partial_clone_dir(target)
        raise

    if not target.is_dir():
        raise GitWorkspaceError("仓库拉取完成后未找到目标文件夹")

    return ClonedGithubRepository(
        path=str(target),
        name=request.folder_name,
        repository_url=parsed.clone_url,
    )
