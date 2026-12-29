"""Tests for Turn-level file checkpoints, conflict-aware restore, symlink/TOCTOU guards, and HTTP API."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import stat
import subprocess
from types import SimpleNamespace

from fastapi import HTTPException
import pytest

from src.node_storage.runtime_state_memory_store import runtime_state_memory_store
from src.web_backend.turn_checkpoint_api import CheckpointRestoreBody, TurnCheckpointApi
from src.workspace_git import turn_checkpoint_restore
from src.workspace_git.turn_checkpoint import (
    CHECKPOINT_INDEX_FILENAME,
    TurnFileCheckpointService,
    capture_turn_checkpoint_before,
    finalize_turn_checkpoint_after,
)


def _init_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "-C", str(repo), "init"], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Tester"], check=True)
    (repo / "tracked.txt").write_text("committed\n", encoding="utf-8")
    (repo / "to_delete.txt").write_text("keep_me\n", encoding="utf-8")
    (repo / "sub").mkdir()
    (repo / "sub" / "nested.txt").write_text("nested_v1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_capture_preview_and_restore_preserves_uncommitted_drafts_and_real_git(tmp_path):
    repo = tmp_path / "repo"
    storage = tmp_path / "node_storage"
    _init_repo(repo)

    # Uncommitted edits & untracked user draft BEFORE the turn starts.
    (repo / "tracked.txt").write_text("user uncommitted draft\n", encoding="utf-8")
    (repo / "draft.txt").write_text("my untracked notes\n", encoding="utf-8")

    head_before = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
    index_hash_before = _sha256_file(repo / ".git" / "index")

    svc = TurnFileCheckpointService(storage)
    before = svc.capture_before_turn(repo, trace_id="trace_1", session_id="sess_1")
    assert before is not None

    # Turn mutates tracked file, untracked draft, deletes a file, and adds a new file.
    (repo / "tracked.txt").write_text("agent rewrite\n", encoding="utf-8")
    (repo / "draft.txt").write_text("agent modified draft\n", encoding="utf-8")
    (repo / "to_delete.txt").unlink()
    (repo / "created.txt").write_text("agent created file\n", encoding="utf-8")

    cp = svc.capture_after_turn(repo, before, trace_id="trace_1", session_id="sess_1")
    assert cp is not None
    assert (storage / CHECKPOINT_INDEX_FILENAME).is_file()
    assert set(cp.changed_paths) == {"created.txt", "draft.txt", "to_delete.txt", "tracked.txt"}
    assert svc.find_by_trace_id("trace_1") == cp
    assert svc.get_checkpoint(cp.checkpoint_id) == cp
    assert [item.checkpoint_id for item in svc.list_checkpoints(session_id="sess_1")] == [cp.checkpoint_id]

    preview = svc.preview_restore(cp)
    assert preview.has_conflicts is False
    by_path = {entry.path: entry for entry in preview.entries}
    assert by_path["created.txt"].change_type == "added"
    assert by_path["to_delete.txt"].change_type == "deleted"
    assert by_path["tracked.txt"].change_type == "modified"
    assert by_path["draft.txt"].change_type == "modified"

    result = svc.restore_checked(cp)
    assert result.conflicts == []
    assert result.skipped == []
    assert set(result.restored) == {"created.txt", "draft.txt", "to_delete.txt", "tracked.txt"}

    # Uncommitted drafts restored verbatim; newly created file removed; deleted file restored.
    assert (repo / "tracked.txt").read_text(encoding="utf-8") == "user uncommitted draft\n"
    assert (repo / "draft.txt").read_text(encoding="utf-8") == "my untracked notes\n"
    assert (repo / "to_delete.txt").read_text(encoding="utf-8") == "keep_me\n"
    assert not (repo / "created.txt").exists()

    # Real .git/HEAD and .git/index must be 100% untouched!
    head_after = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
    assert head_after == head_before
    assert _sha256_file(repo / ".git" / "index") == index_hash_before


def test_conflict_aware_restore_protects_post_turn_edits_and_restores_clean_files(tmp_path):
    repo = tmp_path / "repo"
    storage = tmp_path / "node_storage"
    _init_repo(repo)
    (repo / "clean_mod.txt").write_text("before_clean\n", encoding="utf-8")
    (repo / "conflict_mod.txt").write_text("before_conflict\n", encoding="utf-8")

    svc = TurnFileCheckpointService(storage)
    before = svc.capture_before_turn(repo, trace_id="trace_2", session_id="sess_1")
    assert before is not None

    # Turn edits two files, creates two files, deletes one file.
    (repo / "clean_mod.txt").write_text("turn_clean\n", encoding="utf-8")
    (repo / "conflict_mod.txt").write_text("turn_conflict\n", encoding="utf-8")
    (repo / "new_clean.txt").write_text("turn_new_clean\n", encoding="utf-8")
    (repo / "new_edited.txt").write_text("turn_new_edited\n", encoding="utf-8")
    (repo / "to_delete.txt").unlink()

    cp = svc.capture_after_turn(repo, before, trace_id="trace_2", session_id="sess_1")
    assert cp is not None

    # User edits files AFTER the turn completed!
    (repo / "conflict_mod.txt").write_text("user edited after turn\n", encoding="utf-8")
    (repo / "new_edited.txt").write_text("user kept and edited\n", encoding="utf-8")
    (repo / "to_delete.txt").write_text("user recreated file\n", encoding="utf-8")

    preview = svc.preview_restore(cp)
    assert preview.has_conflicts is True
    entries = {entry.path: entry for entry in preview.entries}
    assert entries["clean_mod.txt"].conflict is False
    assert entries["new_clean.txt"].conflict is False
    for path in ("conflict_mod.txt", "new_edited.txt", "to_delete.txt"):
        assert entries[path].conflict is True
        assert entries[path].conflict_reason == "modified_after_turn"

    result = svc.restore_checked(cp)
    assert sorted(result.restored) == ["clean_mod.txt", "new_clean.txt"]
    assert {c.path: c.reason for c in result.conflicts} == {
        "conflict_mod.txt": "modified_after_turn",
        "new_edited.txt": "modified_after_turn",
        "to_delete.txt": "modified_after_turn",
    }

    # Clean files restored/deleted; conflicting files completely untouched!
    assert (repo / "clean_mod.txt").read_text(encoding="utf-8") == "before_clean\n"
    assert not (repo / "new_clean.txt").exists()
    assert (repo / "conflict_mod.txt").read_text(encoding="utf-8") == "user edited after turn\n"
    assert (repo / "new_edited.txt").read_text(encoding="utf-8") == "user kept and edited\n"
    assert (repo / "to_delete.txt").read_text(encoding="utf-8") == "user recreated file\n"


def test_partial_paths_restore_and_skipped_paths(tmp_path):
    repo = tmp_path / "repo"
    storage = tmp_path / "node_storage"
    _init_repo(repo)

    svc = TurnFileCheckpointService(storage)
    before = svc.capture_before_turn(repo, trace_id="trace_partial")
    (repo / "tracked.txt").write_text("mod_a\n", encoding="utf-8")
    (repo / "sub" / "nested.txt").write_text("mod_b\n", encoding="utf-8")
    cp = svc.capture_after_turn(repo, before, trace_id="trace_partial")
    assert cp is not None

    res = svc.restore_checked(cp, paths=["tracked.txt", "not_in_diff.txt", "../escape.txt"])
    assert res.restored == ["tracked.txt"]
    assert res.conflicts == []
    assert res.skipped == ["not_in_diff.txt", "../escape.txt"]
    assert (repo / "tracked.txt").read_text(encoding="utf-8") == "committed\n"
    assert (repo / "sub" / "nested.txt").read_text(encoding="utf-8") == "mod_b\n"


def test_symlink_escape_and_toctou_swap_rejected(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    outside = tmp_path / "outside_secret.txt"
    outside.write_text("SECRET_DO_NOT_TOUCH\n", encoding="utf-8")
    storage = tmp_path / "node_storage"
    _init_repo(repo)

    svc = TurnFileCheckpointService(storage)
    before = svc.capture_before_turn(repo, trace_id="trace_sec")
    (repo / "tracked.txt").write_text("turn_value\n", encoding="utf-8")
    cp = svc.capture_after_turn(repo, before, trace_id="trace_sec")
    assert cp is not None

    # 1. Symlink rejection (use real symlink if OS permits, otherwise deterministic lstat simulation).
    target = repo / "tracked.txt"
    used_real_symlink = False
    try:
        target.unlink()
        os.symlink(outside, target)
        used_real_symlink = True
    except OSError:
        target.write_text("turn_value\n", encoding="utf-8")
        real_lstat = os.lstat

        def fake_symlink_lstat(path):
            st = real_lstat(path)
            if Path(path).resolve(strict=False) == target.resolve(strict=False):
                return SimpleNamespace(st_mode=stat.S_IFLNK | 0o777, st_dev=st.st_dev, st_ino=st.st_ino)
            return st

        monkeypatch.setattr(turn_checkpoint_restore.os, "lstat", fake_symlink_lstat)

    preview = svc.preview_restore(cp)
    assert preview.has_conflicts is True
    assert preview.conflicts[0].reason == "symlink_path"
    res = svc.restore_checked(cp)
    assert res.restored == []
    assert res.conflicts[0].reason == "symlink_path"
    assert outside.read_text(encoding="utf-8") == "SECRET_DO_NOT_TOUCH\n"

    # Restore regular file for TOCTOU test
    monkeypatch.undo()
    if used_real_symlink:
        target.unlink()
    target.write_text("turn_value\n", encoding="utf-8")

    # 2. TOCTOU swap between evaluate_diff_entry and _verify_target_identity
    real_lstat = os.lstat
    call_count = {"n": 0}

    def fake_toctou_lstat(path):
        st = real_lstat(path)
        if Path(path) == target:
            call_count["n"] += 1
            if call_count["n"] >= 2:
                return SimpleNamespace(st_mode=st.st_mode, st_dev=st.st_dev, st_ino=st.st_ino + 99999)
        return st

    monkeypatch.setattr(turn_checkpoint_restore.os, "lstat", fake_toctou_lstat)
    toctou_res = svc.restore_checked(cp)
    assert toctou_res.restored == []
    assert len(toctou_res.conflicts) == 1
    assert toctou_res.conflicts[0].reason == "toctou_mismatch"
    assert target.read_text(encoding="utf-8") == "turn_value\n"


def test_non_git_worktree_and_noop_turns_skip_cleanly(tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    plain_dir = tmp_path / "plain"
    plain_dir.mkdir()
    (plain_dir / "a.txt").write_text("hello\n", encoding="utf-8")
    storage = tmp_path / "node_storage"
    svc = TurnFileCheckpointService(storage)

    assert svc.capture_before_turn(plain_dir, trace_id="t_plain") is None
    assert svc.last_skip_reason == "not_a_git_worktree"
    assert not (storage / CHECKPOINT_INDEX_FILENAME).exists()

    repo = tmp_path / "repo"
    _init_repo(repo)
    before = svc.capture_before_turn(repo, trace_id="t_noop")
    assert before is not None
    assert svc.capture_after_turn(repo, before, trace_id="t_noop", mutated=False) is None
    assert svc.last_skip_reason == "not_mutated"
    assert svc.capture_after_turn(repo, before, trace_id="t_noop", mutated=True) is None
    assert svc.last_skip_reason == "no_changes"
    assert not (storage / CHECKPOINT_INDEX_FILENAME).exists()


def test_turn_lifecycle_hooks_and_http_api_handlers(tmp_path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    node_dir = tmp_path / "graphs" / "default" / "node_1"
    node_dir.mkdir(parents=True)
    config_path = node_dir / "config.json"
    config_path.write_text(json.dumps({"node_id": "node_1", "state": "idle", "working_path": str(repo)}), encoding="utf-8")

    st = SimpleNamespace(
        safe_graph_id="default",
        entry="node_1",
        config_path=str(config_path),
        trace_id="trace_hook_1",
        session_id="default",
        cfg={"working_path": str(repo)},
        context={"working_path": str(repo)},
    )
    before = capture_turn_checkpoint_before(st)
    assert before is not None
    (repo / "tracked.txt").write_text("hook_edit\n", encoding="utf-8")
    output_message = {"id": "msg_1", "role": "assistant", "parts": [{"type": "text", "text": "done"}]}
    record = finalize_turn_checkpoint_after(st, output_message)
    assert record is not None
    assert output_message["checkpoint_id"] == record.checkpoint_id
    assert st.context["turn_checkpoint_id"] == record.checkpoint_id

    # Exercise TurnCheckpointApi handlers directly
    events: list[tuple] = []
    graph_runtime = SimpleNamespace(
        _sanitize_graph_id=lambda g: g or "default",
        _resolve_existing_node_id=lambda g, n: n,
        _node_config_path=lambda n, g: str(config_path) if n == "node_1" else "",
        _log_graph_event=lambda g, ev, **kw: events.append((g, ev, kw)),
    )
    core = SimpleNamespace(graph_runtime=graph_runtime)
    api = TurnCheckpointApi(core)

    listed = api.list_checkpoints("node_1", graph_id="default", trace_id="trace_hook_1")
    assert len(listed["checkpoints"]) == 1
    cp_id = listed["checkpoints"][0]["checkpoint_id"]
    assert cp_id == record.checkpoint_id

    previewed = api.preview_checkpoint("node_1", cp_id, graph_id="default")
    assert previewed["has_conflicts"] is False
    assert previewed["entries"][0]["path"] == "tracked.txt"

    # Reject restore while node is running
    runtime_state_memory_store.replace(str(config_path), {"state": "working"})
    try:
        with pytest.raises(HTTPException) as exc_info:
            api.restore_checkpoint("node_1", cp_id, graph_id="default")
        assert exc_info.value.status_code == 409

        # Restore succeeds when idle
        runtime_state_memory_store.replace(str(config_path), {"state": "idle"})
        restored = api.restore_checkpoint("node_1", cp_id, body=CheckpointRestoreBody(paths=None), graph_id="default")
        assert restored["restored"] == ["tracked.txt"]
        assert restored["conflicts"] == []
        assert (repo / "tracked.txt").read_text(encoding="utf-8") == "committed\n"
        assert events and events[0][1] == "turn_checkpoint_restored"
    finally:
        runtime_state_memory_store.replace(str(config_path), {})

    # Missing checkpoint -> 404
    with pytest.raises(HTTPException) as not_found:
        api.preview_checkpoint("node_1", "chk_missing", graph_id="default")
    assert not_found.value.status_code == 404
