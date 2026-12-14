from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


GitDiffScope = Literal["unstaged", "staged", "untracked"]
GitActionName = Literal[
    "status",
    "diff",
    "stage",
    "unstage",
    "discard",
    "commit",
    "fetch",
    "pull",
    "push",
    "set_remote_url",
    "read_file",
    "write_file",
]


class GitWorkspaceError(ValueError):
    """Raised when a Git workspace request is invalid or unsupported."""


class GitConflictError(RuntimeError):
    """Raised when a Git or file edit operation conflicts with current repository state."""


class GitCommandError(RuntimeError):
    """Raised when an underlying git command exits with a non-zero status."""

    def __init__(self, message: str, *, stdout: str = "", stderr: str = "", returncode: int = 1) -> None:
        super().__init__(message)
        self.stdout = stdout
        self.stderr = stderr
        self.returncode = returncode


class GitStatusEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")

    path: str
    original_path: str | None = None
    index_status: str
    worktree_status: str
    staged: bool
    unstaged: bool
    untracked: bool
    conflicted: bool


class GitRemoteInfo(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    url: str


class GitStatusResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    is_repo: bool
    workspace_path: str
    repo_root: str = ""
    branch: str = ""
    upstream: str = ""
    ahead: int = 0
    behind: int = 0
    detached: bool = False
    has_commits: bool = True
    merging: bool = False
    rebasing: bool = False
    remote_name: str = ""
    remote_url: str = ""
    remotes: list[GitRemoteInfo] = Field(default_factory=list)
    entries: list[GitStatusEntry] = Field(default_factory=list)


class GitDiffResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    path: str
    scope: GitDiffScope
    patch: str
    is_binary: bool = False
    truncated: bool = False
    editable: bool = False
    not_editable_reason: str = ""


class GitFileContentResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    path: str
    content: str
    sha256: str
    line_ending: Literal["lf", "crlf"]
    size_bytes: int


class GitCommandResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ok: bool
    action: str
    summary: str
    stdout: str = ""
    stderr: str = ""
    status: GitStatusResponse | None = None


class GitOperationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: GitActionName
    path: str = ""
    paths: list[str] = Field(default_factory=list)
    scope: GitDiffScope = "unstaged"
    all: bool = False
    message: str = ""
    remote_name: str = ""
    remote_url: str = ""
    content: str = ""
    expected_sha256: str = ""


class GitRemoteEnvelope(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ok: bool
    data: dict | None = None
    error_kind: Literal["workspace", "conflict", "command"] | None = None
    message: str = ""
    stdout: str = ""
    stderr: str = ""
    returncode: int = 0
