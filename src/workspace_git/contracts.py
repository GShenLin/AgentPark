from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


VcsProvider = Literal["auto", "git", "svn", "perforce"]
ResolvedVcsProvider = Literal["git", "svn", "perforce"]
GitDiffScope = Literal["unstaged", "staged", "untracked", "commit"]
GitIgnoreTarget = Literal["file", "folder", "extension"]
GitActionName = Literal[
    "status",
    "diff",
    "history",
    "commit_detail",
    "commit_diff",
    "stage",
    "unstage",
    "discard",
    "ignore",
    "untrack",
    "commit",
    "fetch",
    "pull",
    "push",
    "set_remote_url",
    "set_p4_config",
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


class PerforceConnectionConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    p4port: str = ""
    p4user: str = ""
    p4client: str = ""


class GitStatusResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    vcs: ResolvedVcsProvider = "git"
    available_vcs: list[ResolvedVcsProvider] = Field(default_factory=list)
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
    p4_config: PerforceConnectionConfig | None = None
    cli_available: bool = True
    unavailable_reason: str = ""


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


class GitCommitRef(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    kind: Literal["head", "branch", "remote", "tag"]


class GitHistoryCommit(BaseModel):
    model_config = ConfigDict(extra="forbid")

    hash: str
    short_hash: str
    parents: list[str] = Field(default_factory=list)
    subject: str
    author_name: str = ""
    author_email: str = ""
    authored_at: str = ""
    refs: list[GitCommitRef] = Field(default_factory=list)
    is_head: bool = False


class GitHistoryResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    commits: list[GitHistoryCommit] = Field(default_factory=list)
    has_more: bool = False


class GitCommitFileEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")

    path: str
    original_path: str | None = None
    status: str


class GitCommitDetailResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    hash: str
    short_hash: str
    parents: list[str] = Field(default_factory=list)
    subject: str
    body: str = ""
    author_name: str = ""
    author_email: str = ""
    authored_at: str = ""
    refs: list[GitCommitRef] = Field(default_factory=list)
    is_head: bool = False
    files: list[GitCommitFileEntry] = Field(default_factory=list)


class GitOperationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: GitActionName
    vcs: VcsProvider = "auto"
    path: str = ""
    original_path: str = ""
    paths: list[str] = Field(default_factory=list)
    scope: GitDiffScope = "unstaged"
    ignore_target: GitIgnoreTarget = "file"
    all: bool = False
    message: str = ""
    remote_name: str = ""
    remote_url: str = ""
    content: str = ""
    expected_sha256: str = ""
    commit: str = ""
    limit: int = 80
    skip: int = 0
    p4_config: PerforceConnectionConfig | None = None


class GitRemoteEnvelope(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ok: bool
    data: dict | None = None
    error_kind: Literal["workspace", "conflict", "command"] | None = None
    message: str = ""
    stdout: str = ""
    stderr: str = ""
    returncode: int = 0
