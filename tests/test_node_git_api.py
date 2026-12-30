"""Node-scoped Git status, diff, edit, stage/commit, discard, push/pull, and remote routing tests."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
from types import SimpleNamespace

from fastapi.testclient import TestClient
import pytest

from src.remote_workspace.operations import WorkspaceOperationRegistry
from src.remote_workspace.protocol import RemoteTask
from src.workspace_git import execute_git_envelope
from tests.test_node_message_queue import queue_app


BASE_URL = "/api/nodes/instances/node/git"


def _git(cwd: Path, *args: str) -> str:
    completed = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        check=True,
    )
    return completed.stdout


def _configure(path: str | Path, **values) -> None:
    config = json.loads(Path(path).read_text(encoding="utf-8"))
    Path(path).write_text(json.dumps({**config, **values}), encoding="utf-8")


def _init_repo_with_remote(tmp_path: Path) -> tuple[Path, Path]:
    bare = tmp_path / "origin.git"
    bare.mkdir()
    _git(bare, "init", "--bare")

    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "user.email", "test@example.com")
    (repo / "hello.txt").write_bytes(b"line1\r\nline2\r\n")
    _git(repo, "add", "hello.txt")
    _git(repo, "commit", "-m", "initial commit")
    _git(repo, "remote", "add", "origin", str(bare))
    branch = _git(repo, "rev-parse", "--abbrev-ref", "HEAD").strip()
    _git(repo, "push", "-u", "origin", branch)
    return repo, bare


def test_non_repo_status_and_developer_guard(queue_app, tmp_path):
    client, app, path = queue_app
    plain_dir = tmp_path / "not-a-repo"
    plain_dir.mkdir()
    _configure(path, working_path=str(plain_dir))

    remote_client = TestClient(
        app,
        client=("10.0.0.9", 12345),
        headers={"X-AgentPark-Client-Id": "remote", "X-AgentPark-Username": "Remote"},
    )
    assert remote_client.get(f"{BASE_URL}/status", params={"graph_id": "work"}).status_code == 403

    response = client.get(f"{BASE_URL}/status", params={"graph_id": "work"})
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["is_repo"] is False
    assert payload["remote_enabled"] is False


def test_full_local_git_workflow_and_inline_edit(queue_app, tmp_path):
    client, _, path = queue_app
    repo, bare = _init_repo_with_remote(tmp_path)
    _configure(path, working_path=str(repo))

    # Modify tracked file and create untracked file
    (repo / "hello.txt").write_bytes(b"line1\r\nline2-edited\r\n")
    (repo / "notes.md").write_text("# New note\nbody\n", encoding="utf-8")

    status_res = client.get(f"{BASE_URL}/status", params={"graph_id": "work"})
    assert status_res.status_code == 200, status_res.text
    status = status_res.json()
    assert status["is_repo"] is True
    assert status["remote_name"] == "origin"
    assert status["remote_url"] == str(bare)
    assert status["remotes"] == [{"name": "origin", "url": str(bare)}]
    by_path = {entry["path"]: entry for entry in status["entries"]}
    assert by_path["hello.txt"]["unstaged"] is True
    assert by_path["notes.md"]["untracked"] is True

    # Diff for unstaged tracked file and untracked file
    diff_tracked = client.get(f"{BASE_URL}/diff", params={"graph_id": "work", "path": "hello.txt", "scope": "unstaged"})
    assert diff_tracked.status_code == 200, diff_tracked.text
    assert "-line2" in diff_tracked.json()["patch"]
    assert "+line2-edited" in diff_tracked.json()["patch"]
    assert diff_tracked.json()["editable"] is True

    diff_untracked = client.get(f"{BASE_URL}/diff", params={"graph_id": "work", "path": "notes.md", "scope": "untracked"})
    assert diff_untracked.status_code == 200, diff_untracked.text
    assert "--- /dev/null" in diff_untracked.json()["patch"]
    assert "+# New note" in diff_untracked.json()["patch"]

    # Inline read + write preserves CRLF and enforces SHA-256 concurrency check
    read_res = client.get(f"{BASE_URL}/file", params={"graph_id": "work", "path": "hello.txt"})
    assert read_res.status_code == 200, read_res.text
    read_data = read_res.json()
    assert read_data["line_ending"] == "crlf"
    assert read_data["content"] == "line1\nline2-edited\n"

    write_res = client.put(
        f"{BASE_URL}/file",
        params={"graph_id": "work"},
        json={"path": "hello.txt", "content": "line1\nline2-saved\n", "expected_sha256": read_data["sha256"]},
    )
    assert write_res.status_code == 200, write_res.text
    assert (repo / "hello.txt").read_bytes() == b"line1\r\nline2-saved\r\n"

    stale_write = client.put(
        f"{BASE_URL}/file",
        params={"graph_id": "work"},
        json={"path": "hello.txt", "content": "overwrite", "expected_sha256": read_data["sha256"]},
    )
    assert stale_write.status_code == 409

    # Path traversal is rejected
    bad_path = client.get(f"{BASE_URL}/file", params={"graph_id": "work", "path": "../outside.txt"})
    assert bad_path.status_code == 422

    # Discard untracked file deletes it
    discard_untracked = client.post(
        f"{BASE_URL}/action",
        params={"graph_id": "work"},
        json={"action": "discard", "path": "notes.md", "scope": "untracked"},
    )
    assert discard_untracked.status_code == 200, discard_untracked.text
    assert not (repo / "notes.md").exists()

    # Stage, unstage, stage again, commit, and push
    stage_res = client.post(
        f"{BASE_URL}/action",
        params={"graph_id": "work"},
        json={"action": "stage", "paths": ["hello.txt"]},
    )
    assert stage_res.status_code == 200, stage_res.text
    assert stage_res.json()["status"]["entries"][0]["staged"] is True

    unstage_res = client.post(
        f"{BASE_URL}/action",
        params={"graph_id": "work"},
        json={"action": "unstage", "paths": ["hello.txt"]},
    )
    assert unstage_res.status_code == 200, unstage_res.text
    assert unstage_res.json()["status"]["entries"][0]["staged"] is False

    stage_all = client.post(
        f"{BASE_URL}/action",
        params={"graph_id": "work"},
        json={"action": "stage", "all": True},
    )
    assert stage_all.status_code == 200

    commit_res = client.post(
        f"{BASE_URL}/action",
        params={"graph_id": "work"},
        json={"action": "commit", "message": "update hello"},
    )
    assert commit_res.status_code == 200, commit_res.text
    assert commit_res.json()["status"]["ahead"] == 1
    assert commit_res.json()["status"]["entries"] == []

    push_res = client.post(
        f"{BASE_URL}/action",
        params={"graph_id": "work"},
        json={"action": "push"},
    )
    assert push_res.status_code == 200, push_res.text
    assert push_res.json()["status"]["ahead"] == 0

    # Push a new commit from a second clone, then fetch & pull
    other = tmp_path / "other"
    _git(tmp_path, "clone", str(bare), str(other))
    _git(other, "config", "user.name", "Peer")
    _git(other, "config", "user.email", "peer@example.com")
    (other / "peer.txt").write_text("from peer\n", encoding="utf-8")
    _git(other, "add", "peer.txt")
    _git(other, "commit", "-m", "peer commit")
    _git(other, "push")

    fetch_res = client.post(f"{BASE_URL}/action", params={"graph_id": "work"}, json={"action": "fetch"})
    assert fetch_res.status_code == 200, fetch_res.text
    assert fetch_res.json()["status"]["behind"] == 1

    pull_res = client.post(f"{BASE_URL}/action", params={"graph_id": "work"}, json={"action": "pull"})
    assert pull_res.status_code == 200, pull_res.text
    assert pull_res.json()["status"]["behind"] == 0
    assert (repo / "peer.txt").read_text(encoding="utf-8") == "from peer\n"

    # Discard tracked modification restores original content
    (repo / "peer.txt").write_text("temporary\n", encoding="utf-8")
    discard_tracked = client.post(
        f"{BASE_URL}/action",
        params={"graph_id": "work"},
        json={"action": "discard", "path": "peer.txt", "scope": "unstaged"},
    )
    assert discard_tracked.status_code == 200, discard_tracked.text
    assert (repo / "peer.txt").read_text(encoding="utf-8") == "from peer\n"


def test_remote_git_capability_and_routing(queue_app, tmp_path, monkeypatch):
    import src.web_backend.node_git_api as module

    client, app, path = queue_app
    remote_repo, _ = _init_repo_with_remote(tmp_path)
    (remote_repo / "hello.txt").write_bytes(b"line1\r\nremote-edit\r\n")
    _configure(path, working_path=str(remote_repo), remote_enabled=True, remote_worker_id="worker-git-1")

    def forbid_local(*args, **kwargs):
        raise AssertionError("Remote Git node must not execute locally on server")

    monkeypatch.setattr(module, "execute_git_operation", forbid_local)

    registry = WorkspaceOperationRegistry()
    assert "workspace_git" in registry.capabilities
    tasks = []

    def execute_via_registry(payload):
        tasks.append(payload)
        task = RemoteTask(
            task_id=payload["task_id"],
            tool_name=payload["tool_name"],
            working_path=payload["working_path"],
            arguments=payload["arguments"],
            timeout_seconds=payload["timeout_seconds"],
        )
        return registry.execute(task)

    service = SimpleNamespace(
        _wait_online=lambda *_: {"capabilities": list(registry.capabilities)},
        _execute=execute_via_registry,
    )
    app.state.test_core.remote_workspace_api = service

    status_res = client.get(f"{BASE_URL}/status", params={"graph_id": "work"})
    assert status_res.status_code == 200, status_res.text
    status = status_res.json()
    assert status["is_repo"] is True
    assert status["remote_enabled"] is True
    assert status["remote_worker_id"] == "worker-git-1"
    assert status["entries"][0]["path"] == "hello.txt"
    assert tasks[0]["tool_name"] == "workspace_git"
    assert tasks[0]["worker_id"] == "worker-git-1"

    # Remote stale SHA conflict propagates as 409
    bad_write = client.put(
        f"{BASE_URL}/file",
        params={"graph_id": "work"},
        json={"path": "hello.txt", "content": "x", "expected_sha256": "0" * 64},
    )
    assert bad_write.status_code == 409

    # Remote set_remote_url routes through workspace_git
    updated_url = "https://example.com/remote/updated.git"
    set_url_res = client.post(
        f"{BASE_URL}/action",
        params={"graph_id": "work"},
        json={"action": "set_remote_url", "remote_name": "origin", "remote_url": updated_url},
    )
    assert set_url_res.status_code == 200, set_url_res.text
    assert set_url_res.json()["status"]["remote_url"] == updated_url
    assert _git(remote_repo, "remote", "get-url", "origin").strip() == updated_url

    # Missing capability on outdated remote worker returns clear 422
    service._wait_online = lambda *_: {"capabilities": ["read_file"]}
    outdated = client.get(f"{BASE_URL}/status", params={"graph_id": "work"})
    assert outdated.status_code == 422

    # Direct envelope sanity check
    env_raw = execute_git_envelope(remote_repo, {"action": "status"})
    assert json.loads(env_raw)["ok"] is True


def test_set_remote_url_local_multi_remote_and_initial_remote(queue_app, tmp_path):
    client, _, path = queue_app
    repo, bare = _init_repo_with_remote(tmp_path)
    mirror = tmp_path / "mirror.git"
    mirror.mkdir()
    _git(mirror, "init", "--bare")
    _git(repo, "remote", "add", "upstream", "https://example.com/upstream/original.git")
    _configure(path, working_path=str(repo))

    # Update origin URL
    update_origin = client.post(
        f"{BASE_URL}/action",
        params={"graph_id": "work"},
        json={"action": "set_remote_url", "remote_name": "origin", "remote_url": str(mirror)},
    )
    assert update_origin.status_code == 200, update_origin.text
    origin_payload = update_origin.json()
    assert origin_payload["status"]["remote_name"] == "origin"
    assert origin_payload["status"]["remote_url"] == str(mirror)
    assert _git(repo, "remote", "get-url", "origin").strip() == str(mirror)

    # Update specific secondary remote
    new_upstream = "https://example.com/upstream/renamed.git"
    update_upstream = client.post(
        f"{BASE_URL}/action",
        params={"graph_id": "work"},
        json={"action": "set_remote_url", "remote_name": "upstream", "remote_url": new_upstream},
    )
    assert update_upstream.status_code == 200, update_upstream.text
    remotes_by_name = {item["name"]: item["url"] for item in update_upstream.json()["status"]["remotes"]}
    assert remotes_by_name["origin"] == str(mirror)
    assert remotes_by_name["upstream"] == new_upstream
    assert _git(repo, "remote", "get-url", "upstream").strip() == new_upstream

    # Validation failures return 422
    assert (
        client.post(
            f"{BASE_URL}/action",
            params={"graph_id": "work"},
            json={"action": "set_remote_url", "remote_name": "origin", "remote_url": "   "},
        ).status_code
        == 422
    )
    assert (
        client.post(
            f"{BASE_URL}/action",
            params={"graph_id": "work"},
            json={"action": "set_remote_url", "remote_name": "origin", "remote_url": "--upload-pack=bad"},
        ).status_code
        == 422
    )
    assert (
        client.post(
            f"{BASE_URL}/action",
            params={"graph_id": "work"},
            json={"action": "set_remote_url", "remote_name": "missing", "remote_url": str(bare)},
        ).status_code
        == 422
    )

    # Repo with no remotes adds origin on save
    fresh = tmp_path / "fresh"
    fresh.mkdir()
    _git(fresh, "init")
    _configure(path, working_path=str(fresh))
    initial_status = client.get(f"{BASE_URL}/status", params={"graph_id": "work"}).json()
    assert initial_status["remote_name"] == ""
    assert initial_status["remote_url"] == ""
    assert initial_status["remotes"] == []

    add_origin = client.post(
        f"{BASE_URL}/action",
        params={"graph_id": "work"},
        json={"action": "set_remote_url", "remote_url": str(bare)},
    )
    assert add_origin.status_code == 200, add_origin.text
    added = add_origin.json()["status"]
    assert added["remote_name"] == "origin"
    assert added["remote_url"] == str(bare)
    assert _git(fresh, "remote", "get-url", "origin").strip() == str(bare)


def test_git_history_tree_commit_detail_and_diff(queue_app, tmp_path):
    client, _, path = queue_app
    repo, _ = _init_repo_with_remote(tmp_path)
    default_branch = _git(repo, "rev-parse", "--abbrev-ref", "HEAD").strip()

    # Create a feature branch, commit on both branches, tag, and merge to form a real graph
    _git(repo, "checkout", "-b", "feat/history")
    (repo / "feature.py").write_text("def greet():\n    return 'hi'\n", encoding="utf-8")
    _git(repo, "add", "feature.py")
    _git(repo, "commit", "-m", "add feature\n\nDetailed feature body.")
    feat_sha = _git(repo, "rev-parse", "HEAD").strip()
    _git(repo, "tag", "v1.0.0")

    _git(repo, "checkout", default_branch)
    (repo / "hello.txt").write_text("line1\nmain-change\n", encoding="utf-8")
    _git(repo, "add", "hello.txt")
    _git(repo, "commit", "-m", "main update")

    _git(repo, "merge", "--no-ff", "feat/history", "-m", "merge feat/history")
    merge_sha = _git(repo, "rev-parse", "HEAD").strip()

    _configure(path, working_path=str(repo))

    # Paginated history returns topological commit graph with refs & parents
    page1 = client.get(f"{BASE_URL}/history", params={"graph_id": "work", "limit": 2, "skip": 0})
    assert page1.status_code == 200, page1.text
    data1 = page1.json()
    assert data1["has_more"] is True
    assert len(data1["commits"]) == 2
    head_commit = data1["commits"][0]
    assert head_commit["hash"] == merge_sha
    assert head_commit["is_head"] is True
    assert len(head_commit["parents"]) == 2
    assert any(ref["kind"] == "head" and ref["name"] == default_branch for ref in head_commit["refs"])

    page2 = client.get(f"{BASE_URL}/history", params={"graph_id": "work", "limit": 10, "skip": 2})
    assert page2.status_code == 200, page2.text
    data2 = page2.json()
    assert data2["has_more"] is False
    all_commits = data1["commits"] + data2["commits"]
    by_hash = {item["hash"]: item for item in all_commits}
    assert feat_sha in by_hash
    feat_refs = {(ref["kind"], ref["name"]) for ref in by_hash[feat_sha]["refs"]}
    assert ("branch", "feat/history") in feat_refs
    assert ("tag", "v1.0.0") in feat_refs

    # Commit detail includes body and changed files
    detail_res = client.get(f"{BASE_URL}/commit", params={"graph_id": "work", "commit": feat_sha})
    assert detail_res.status_code == 200, detail_res.text
    detail = detail_res.json()
    assert detail["subject"] == "add feature"
    assert detail["body"] == "Detailed feature body."
    assert detail["files"] == [{"path": "feature.py", "original_path": None, "status": "A"}]

    # Commit file diff returns unified patch in read-only commit scope
    diff_res = client.get(
        f"{BASE_URL}/commit-diff",
        params={"graph_id": "work", "commit": feat_sha, "path": "feature.py"},
    )
    assert diff_res.status_code == 200, diff_res.text
    diff_data = diff_res.json()
    assert diff_data["scope"] == "commit"
    assert diff_data["editable"] is False
    assert "+def greet():" in diff_data["patch"]

    # Invalid commit hash and path traversal are rejected cleanly
    assert client.get(f"{BASE_URL}/commit", params={"graph_id": "work", "commit": "--bad"}).status_code == 422
    assert (
        client.get(
            f"{BASE_URL}/commit-diff",
            params={"graph_id": "work", "commit": feat_sha, "path": "../escape.txt"},
        ).status_code
        == 422
    )

    # Fresh empty repo with no commits returns empty history instead of crashing
    empty_repo = tmp_path / "empty-history"
    empty_repo.mkdir()
    _git(empty_repo, "init")
    _configure(path, working_path=str(empty_repo))
    empty_res = client.get(f"{BASE_URL}/history", params={"graph_id": "work"})
    assert empty_res.status_code == 200, empty_res.text
    assert empty_res.json() == {"commits": [], "has_more": False}


def test_git_ignore_file_folder_extension_and_untrack_keep_local(queue_app, tmp_path):
    client, _, path = queue_app
    repo, _ = _init_repo_with_remote(tmp_path)
    _configure(path, working_path=str(repo))

    (repo / ".codex-attachments" / "uuid-1").mkdir(parents=True)
    (repo / ".codex-attachments" / "uuid-1" / "1000104138.jpg").write_bytes(b"img")
    (repo / "artifacts" / "intraday-zones").mkdir(parents=True)
    (repo / "artifacts" / "intraday-zones" / "preview.png").write_bytes(b"png")
    (repo / "temp.log").write_text("log\n", encoding="utf-8")
    (repo / "Makefile").write_text("all:\n", encoding="utf-8")

    # Ignore exact file
    res_file = client.post(
        f"{BASE_URL}/action",
        params={"graph_id": "work"},
        json={"action": "ignore", "path": "artifacts/intraday-zones/preview.png", "ignore_target": "file"},
    )
    assert res_file.status_code == 200, res_file.text
    entries_after_file = {item["path"] for item in res_file.json()["status"]["entries"]}
    assert "artifacts/intraday-zones/preview.png" not in entries_after_file
    assert ".gitignore" in entries_after_file

    # Duplicate ignore does not duplicate line in .gitignore
    res_dup = client.post(
        f"{BASE_URL}/action",
        params={"graph_id": "work"},
        json={"action": "ignore", "path": "artifacts/intraday-zones/preview.png", "ignore_target": "file"},
    )
    assert res_dup.status_code == 200, res_dup.text
    gitignore_lines = (repo / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert gitignore_lines.count("/artifacts/intraday-zones/preview.png") == 1

    # Ignore top-level folder removes nested untracked file from status
    res_folder = client.post(
        f"{BASE_URL}/action",
        params={"graph_id": "work"},
        json={"action": "ignore", "path": ".codex-attachments", "ignore_target": "folder"},
    )
    assert res_folder.status_code == 200, res_folder.text
    entries_after_folder = {item["path"] for item in res_folder.json()["status"]["entries"]}
    assert ".codex-attachments/uuid-1/1000104138.jpg" not in entries_after_folder
    assert "/.codex-attachments/" in (repo / ".gitignore").read_text(encoding="utf-8").splitlines()

    # Ignore extension hides matching untracked files
    res_ext = client.post(
        f"{BASE_URL}/action",
        params={"graph_id": "work"},
        json={"action": "ignore", "path": "temp.log", "ignore_target": "extension"},
    )
    assert res_ext.status_code == 200, res_ext.text
    entries_after_ext = {item["path"] for item in res_ext.json()["status"]["entries"]}
    assert "temp.log" not in entries_after_ext
    assert "*.log" in (repo / ".gitignore").read_text(encoding="utf-8").splitlines()

    # Extensionless file rejects extension ignore cleanly
    bad_ext = client.post(
        f"{BASE_URL}/action",
        params={"graph_id": "work"},
        json={"action": "ignore", "path": "Makefile", "ignore_target": "extension"},
    )
    assert bad_ext.status_code == 422

    # Ignoring a regular file with ignore_target="folder" is rejected
    bad_folder = client.post(
        f"{BASE_URL}/action",
        params={"graph_id": "work"},
        json={"action": "ignore", "path": "Makefile", "ignore_target": "folder"},
    )
    assert bad_folder.status_code == 422

    # Untrack tracked file removes it from Git index while keeping the local file
    untrack_res = client.post(
        f"{BASE_URL}/action",
        params={"graph_id": "work"},
        json={"action": "untrack", "path": "hello.txt"},
    )
    assert untrack_res.status_code == 200, untrack_res.text
    assert (repo / "hello.txt").exists()
    hello_entries = [item for item in untrack_res.json()["status"]["entries"] if item["path"] == "hello.txt"]
    assert any(item["staged"] is True and item["index_status"] == "D" for item in hello_entries)
    assert any(item["untracked"] is True for item in hello_entries)


