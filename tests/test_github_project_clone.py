from __future__ import annotations

import os
from pathlib import Path
import stat
import subprocess
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from pydantic import ValidationError

from src.web_backend.directory_api import clone_github_repo
from src.web_backend.route_registry import ApiRouteRegistry
from src.workspace_git import (
    CloneGithubRepositoryRequest,
    GitCommandError,
    GitWorkspaceError,
    ParsedGithubRepository,
    clone_github_repository,
    parse_github_repository_url,
)


@pytest.mark.parametrize(
    ("raw_url", "expected_owner", "expected_repo", "expected_clone_url"),
    [
        ("https://github.com/octocat/hello-world", "octocat", "hello-world", "https://github.com/octocat/hello-world.git"),
        ("https://github.com/octocat/hello-world.git", "octocat", "hello-world", "https://github.com/octocat/hello-world.git"),
        ("https://www.github.com/octocat/hello-world/", "octocat", "hello-world", "https://github.com/octocat/hello-world.git"),
        ("http://github.com/octocat/hello.world", "octocat", "hello.world", "https://github.com/octocat/hello.world.git"),
        ("github.com/octocat/hello_world", "octocat", "hello_world", "https://github.com/octocat/hello_world.git"),
        ("git@github.com:octocat/hello-world", "octocat", "hello-world", "git@github.com:octocat/hello-world.git"),
        ("git@github.com:octocat/hello-world.git", "octocat", "hello-world", "git@github.com:octocat/hello-world.git"),
        ("ssh://git@github.com/octocat/hello-world.git", "octocat", "hello-world", "ssh://git@github.com/octocat/hello-world.git"),
    ],
)
def test_parse_github_repository_url_accepts_supported_formats(
    raw_url: str,
    expected_owner: str,
    expected_repo: str,
    expected_clone_url: str,
):
    parsed = parse_github_repository_url(raw_url)
    assert parsed == ParsedGithubRepository(
        owner=expected_owner,
        repo=expected_repo,
        clone_url=expected_clone_url,
    )


@pytest.mark.parametrize(
    "bad_url",
    [
        "",
        "   ",
        "--upload-pack=evil",
        "file:///tmp/repo",
        "https://gitlab.com/octocat/hello-world",
        "https://github.com/octocat",
        "https://github.com/octocat/hello-world/tree/main",
        "https://github.com/octocat/hello-world?tab=readme",
        "https://github.com/octocat/hello-world#readme",
        "https://user:token@github.com/octocat/hello-world.git",
        "ssh://other@github.com/octocat/hello-world.git",
        "git@gitlab.com:octocat/hello-world.git",
        "https://github.com/octocat/..",
        "https://github.com/octocat/hello world",
    ],
)
def test_parse_github_repository_url_rejects_invalid_and_unsafe_inputs(bad_url: str):
    with pytest.raises(GitWorkspaceError):
        parse_github_repository_url(bad_url)


@pytest.mark.parametrize(
    "bad_name",
    ["", " ", ".", "..", "../escape", "a/b", "a\\b", "CON", "nul.txt", "trailing.", "trailing "],
)
def test_clone_request_rejects_invalid_folder_names(tmp_path: Path, bad_name: str):
    with pytest.raises(ValidationError):
        CloneGithubRepositoryRequest(
            repository_url="https://github.com/octocat/hello-world",
            parent_path=str(tmp_path),
            folder_name=bad_name,
        )


def _create_local_bare_repo(root: Path) -> Path:
    source = root / "source"
    bare = root / "remote.git"
    source.mkdir()
    subprocess.run(["git", "init"], cwd=source, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=source, check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=source, check=True)
    (source / "README.md").write_text("# Hello\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=source, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=source, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    subprocess.run(["git", "clone", "--bare", str(source), str(bare)], cwd=root, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    return bare


def test_clone_github_repository_clones_into_chosen_folder_name(tmp_path: Path, monkeypatch):
    bare = _create_local_bare_repo(tmp_path)
    parent = tmp_path / "projects"
    parent.mkdir()

    def fake_parse(_url: str) -> ParsedGithubRepository:
        return ParsedGithubRepository(owner="octocat", repo="hello-world", clone_url=str(bare))

    monkeypatch.setattr("src.workspace_git.clone.parse_github_repository_url", fake_parse)

    request = CloneGithubRepositoryRequest(
        repository_url="https://github.com/octocat/hello-world",
        parent_path=str(parent),
        folder_name="custom-folder",
    )
    cloned = clone_github_repository(request)

    target = parent / "custom-folder"
    assert cloned.path == str(target)
    assert cloned.name == "custom-folder"
    assert (target / "README.md").read_text(encoding="utf-8") == "# Hello\n"
    assert (target / ".git").is_dir()

    with pytest.raises(FileExistsError):
        clone_github_repository(request)


def test_clone_github_repository_cleans_up_partial_directory_on_failure(tmp_path: Path, monkeypatch):
    parent = tmp_path / "projects"
    parent.mkdir()
    target = parent / "partial-repo"

    def fake_run_git(cwd: Path, args: list[str], *, timeout: float):
        assert cwd == parent
        assert args == ["clone", "--", "https://github.com/octocat/hello-world.git", str(target)]
        assert timeout == 180.0
        nested = target / ".git" / "objects"
        nested.mkdir(parents=True)
        readonly = nested / "pack.idx"
        readonly.write_text("partial", encoding="utf-8")
        os.chmod(readonly, stat.S_IREAD)
        raise GitCommandError("timed out", stderr="Command timed out.", returncode=124)

    monkeypatch.setattr("src.workspace_git.clone.run_git", fake_run_git)

    request = CloneGithubRepositoryRequest(
        repository_url="https://github.com/octocat/hello-world",
        parent_path=str(parent),
        folder_name="partial-repo",
    )
    with pytest.raises(GitCommandError) as exc_info:
        clone_github_repository(request)
    assert exc_info.value.returncode == 124
    assert not target.exists()


def test_http_contract_error_mapping_and_developer_guard(tmp_path: Path, monkeypatch):
    app = FastAPI()
    app.post("/api/files/git-clone")(clone_github_repo)
    client = TestClient(app)

    payload = {
        "repository_url": "https://github.com/octocat/hello-world",
        "parent_path": str(tmp_path),
        "folder_name": "my-repo",
    }

    assert client.post("/api/files/git-clone", json={**payload, "repository_url": "https://gitlab.com/a/b"}).status_code == 422
    assert client.post("/api/files/git-clone", json={**payload, "folder_name": "../escape"}).status_code == 422
    assert client.post("/api/files/git-clone", json={**payload, "unexpected": True}).status_code == 422
    assert client.post("/api/files/git-clone", json={**payload, "parent_path": str(tmp_path / "missing")}).status_code == 404

    (tmp_path / "my-repo").mkdir()
    assert client.post("/api/files/git-clone", json=payload).status_code == 409

    def fail_clone(_req):
        raise GitCommandError("repo not found", stderr="Repository not found.", returncode=128)

    monkeypatch.setattr("src.web_backend.directory_api.clone_github_repository", fail_clone)
    failed = client.post("/api/files/git-clone", json={**payload, "folder_name": "new-repo"})
    assert failed.status_code == 502
    assert "Repository not found." in failed.json()["detail"]

    def timeout_clone(_req):
        raise GitCommandError("timeout", stderr="Command timed out.", returncode=124)

    monkeypatch.setattr("src.web_backend.directory_api.clone_github_repository", timeout_clone)
    timed_out = client.post("/api/files/git-clone", json={**payload, "folder_name": "new-repo"})
    assert timed_out.status_code == 504
    assert "超时" in timed_out.json()["detail"]

    # Verify ApiRouteRegistry enforces require_developer on /api/files/git-clone.
    route_entry = [entry for entry in ApiRouteRegistry.ROUTES if entry[1] == "/api/files/git-clone"]
    assert len(route_entry) == 1
    assert route_entry[0][0] == "post"

    guarded_app = FastAPI()

    def deny_non_developer(_request=None):
        raise HTTPException(status_code=403, detail="Developer permission is required")

    dummy_core = SimpleNamespace(
        access_api=SimpleNamespace(require_developer=deny_non_developer, require_registered_user=lambda _r=None: None),
        node_ops=SimpleNamespace(require_node_visible=lambda *_a, **_k: None),
        node_windows=SimpleNamespace(focus=lambda *_a, **_k: None, status=lambda *_a, **_k: None),
    )

    # Register only the /api/files/git-clone route through ApiRouteRegistry logic.
    monkeypatch.setattr(ApiRouteRegistry, "ROUTES", route_entry)
    ApiRouteRegistry.register(guarded_app, dummy_core)
    guarded_client = TestClient(guarded_app)
    assert guarded_client.post("/api/files/git-clone", json=payload).status_code == 403
