import json
import subprocess
from pathlib import Path
from threading import Event

import pytest

from src.message_protocol import build_text_envelope, envelope_text
from src.node_storage import runtime_paths
from src.node_storage.node_config_service import node_config_service
from src.node_storage.runtime_state_memory_store import runtime_state_memory_store
from src.runtime_events.event_config_store import default_event_config
from src.runtime_events.event_models import CompiledReceiver, CompiledReceiverGroup, RuntimeEventEnvelope
from src.runtime_events.event_registry import EventConfigError
from src.runtime_events.existing_node_dispatch import ACTION
from src.runtime_events.node_dispatch import _dispatch_message
from src.runtime_events.workspace_changes import (
    capture_workspace_snapshot,
    diff_workspace_snapshot,
    resolve_local_working_path,
)
from src.web_backend import graph_node_execution
from src.web_backend.graph_runner_runtime import _GraphRunnerWakeSignal
from src.web_backend.graph_runner_state import GraphExecutor, GraphRunnerState
from tests.test_node_message_queue import queue_app


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(cwd), *args],
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")
    (repo / ".gitignore").write_text("ignored.log\nbuild/\n", encoding="utf-8")
    (repo / "tracked.py").write_text("print('v1')\n", encoding="utf-8")
    (repo / "remove_me.txt").write_text("bye\n", encoding="utf-8")
    sub = repo / "sub"
    sub.mkdir()
    (sub / "inside.py").write_text("x = 1\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")


def test_git_workspace_snapshot_detects_working_tree_and_ignores_untouched_dirty_files(tmp_path: Path):
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    # Pre-existing dirty file that will NOT be modified during the turn.
    (repo / "sub" / "inside.py").write_text("x = 2\n", encoding="utf-8")

    before = capture_workspace_snapshot(str(repo))
    assert before is not None and before.mode == "git"

    # No changes yet -> empty diff even though inside.py was already dirty before the turn.
    unchanged = diff_workspace_snapshot(before)
    assert not unchanged.has_changes
    assert unchanged.to_payload_fields()["changed_files"] == []

    # Ignored file should not trigger.
    (repo / "ignored.log").write_text("debug\n", encoding="utf-8")
    assert not diff_workspace_snapshot(before).has_changes

    # Modify tracked file, add untracked file, delete tracked file, and re-edit pre-existing dirty file.
    (repo / "tracked.py").write_text("print('v2')\n", encoding="utf-8")
    (repo / "new_file.py").write_text("ok = True\n", encoding="utf-8")
    (repo / "remove_me.txt").unlink()
    (repo / "sub" / "inside.py").write_text("x = 3\n", encoding="utf-8")

    summary = diff_workspace_snapshot(before)
    assert summary.has_changes
    fields = summary.to_payload_fields()
    assert fields["has_file_changes"] is True
    assert fields["changed_files_count"] == 4
    assert fields["changed_files"] == [
        "A new_file.py",
        "D remove_me.txt",
        "M sub/inside.py",
        "M tracked.py",
    ]


def test_git_workspace_snapshot_detects_committed_changes_and_subdirectory_scope(tmp_path: Path):
    repo = tmp_path / "repo"
    _init_git_repo(repo)

    before_sub = capture_workspace_snapshot(str(repo / "sub"))
    assert before_sub is not None and before_sub.mode == "git"

    # Change outside sub/ should NOT appear in sub/'s diff; change inside sub/ committed should appear.
    (repo / "tracked.py").write_text("print('outside')\n", encoding="utf-8")
    (repo / "sub" / "inside.py").write_text("x = 99\n", encoding="utf-8")
    (repo / "sub" / "added.py").write_text("y = 2\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "turn commit")

    summary = diff_workspace_snapshot(before_sub)
    assert summary.has_changes
    assert summary.to_payload_fields()["changed_files"] == [
        "A added.py",
        "M inside.py",
    ]


def test_non_git_workspace_snapshot_fallback_and_remote_skip(tmp_path: Path):
    workspace = tmp_path / "plain"
    workspace.mkdir()
    (workspace / "keep.txt").write_text("abc", encoding="utf-8")
    (workspace / "delete.txt").write_text("old", encoding="utf-8")

    before = capture_workspace_snapshot(str(workspace))
    assert before is not None and before.mode == "scan"

    # Ignored dirs/files should not trigger.
    cache_dir = workspace / "__pycache__"
    cache_dir.mkdir()
    (cache_dir / "mod.pyc").write_bytes(b"\x00\x01")
    assert not diff_workspace_snapshot(before).has_changes

    # Same-length modification + add + delete.
    (workspace / "keep.txt").write_text("xyz", encoding="utf-8")
    (workspace / "added.md").write_text("# hi\n", encoding="utf-8")
    (workspace / "delete.txt").unlink()

    summary = diff_workspace_snapshot(before)
    assert summary.has_changes
    assert summary.to_payload_fields()["changed_files"] == [
        "A added.md",
        "D delete.txt",
        "M keep.txt",
    ]

    assert resolve_local_working_path({"working_path": str(workspace), "remote_enabled": True}, {}) == ""
    assert resolve_local_working_path({"working_path": str(workspace)}, {}) == str(workspace.resolve())


@pytest.mark.parametrize(
    ("event", "value", "expected_error"),
    [
        ("OnInput", True, "only valid for WorkPersisted"),
        ("WorkPersisted", "yes", "must be boolean"),
    ],
)
def test_only_when_files_changed_validation(queue_app, event, value, expected_error):
    _, app, path = queue_app
    source_dir = Path(path).parent.with_name("source")
    source_dir.mkdir(exist_ok=True)
    (source_dir / "config.json").write_text(
        json.dumps({"node_id": "source", "graph_id": "work", "type_id": "agent_node"}),
        encoding="utf-8",
    )
    config = default_event_config()
    config["rules"] = {
        event: {
            "work": {
                "source": [
                    {
                        "action": ACTION,
                        "target": "node",
                        "only_when_files_changed": value,
                        "params": {"graph_id": "work", "mode": "message", "message": "review"},
                    }
                ]
            }
        }
    }
    domain = app.state.test_core.runtime_events
    with pytest.raises(EventConfigError) as raised:
        domain.registry.compile(config, strict_sources=True)
    assert expected_error in raised.value.errors[0]["message"]


def test_only_when_files_changed_filters_handlers_and_attaches_file_list(queue_app):
    _, app, path = queue_app
    source_dir = Path(path).parent.with_name("source")
    source_dir.mkdir(exist_ok=True)
    (source_dir / "config.json").write_text(
        json.dumps({"node_id": "source", "graph_id": "work", "type_id": "agent_node"}),
        encoding="utf-8",
    )
    always_dir = Path(path).parent.with_name("always_node")
    always_dir.mkdir(exist_ok=True)
    (always_dir / "config.json").write_text(
        json.dumps({"node_id": "always_node", "graph_id": "work", "type_id": "agent_node"}),
        encoding="utf-8",
    )

    config = default_event_config()
    config["rules"] = {
        "WorkPersisted": {
            "work": {
                "source": [
                    {
                        "action": ACTION,
                        "target": "always_node",
                        "params": {"graph_id": "work", "mode": "message", "message": "always notify"},
                    },
                    {
                        "action": ACTION,
                        "target": "node",
                        "only_when_files_changed": True,
                        "params": {
                            "graph_id": "work",
                            "mode": "message",
                            "message": "review changes",
                            "include_persisted": True,
                        },
                    },
                ]
            }
        }
    }
    domain = app.state.test_core.runtime_events
    domain.registry._active = domain.registry.compile(config, strict_sources=True)

    # Without file changes: only unconditional handler runs.
    no_change = domain.emit(
        event="WorkPersisted",
        graph_id="work",
        node_id="source",
        node_type_id="agent_node",
        trace_id="trace-1",
        payload={
            "session_id": "default",
            "final_message_preview": "只是问答",
            "has_file_changes": False,
            "changed_files_count": 0,
            "changed_files": [],
        },
    )
    assert no_change["matched"] == 2
    assert no_change["executed"] == 1
    assert not no_change["errors"]
    assert len(runtime_state_memory_store.snapshot(str(always_dir / "config.json"))["pending"]) == 1
    assert not runtime_state_memory_store.snapshot(path).get("pending")

    # With file changes: both run and review message includes changed files list.
    with_change = domain.emit(
        event="WorkPersisted",
        graph_id="work",
        node_id="source",
        node_type_id="agent_node",
        trace_id="trace-2",
        payload={
            "session_id": "default",
            "working_path": "/repo/app",
            "final_message_preview": "已修复 bug",
            "has_file_changes": True,
            "changed_files_count": 2,
            "changed_files": ["M src/main.py", "A tests/test_main.py"],
        },
    )
    assert with_change["matched"] == 2
    assert with_change["executed"] == 2
    assert not with_change["errors"]
    [review_item] = runtime_state_memory_store.snapshot(path)["pending"]
    review_text = envelope_text(review_item["payload"])
    assert "working_path: /repo/app" in review_text
    assert "changed_files (2):" in review_text
    assert "- M src/main.py" in review_text
    assert "- A tests/test_main.py" in review_text
    assert "final_message_preview: 已修复 bug" in review_text


def test_dispatch_message_includes_changed_files():
    group = CompiledReceiverGroup(
        group_id="companion",
        graph_id="Companion",
        merge_target=CompiledReceiver("Companion", "Companion"),
    )
    envelope = RuntimeEventEnvelope(
        event_id="evt_1",
        event="WorkPersisted",
        ts="2026-12-10T10:00:00+08:00",
        source_graph_id="work",
        source_node_id="coder",
        source_node_type_id="agent_node",
        trace_id="trace-9",
        payload={
            "working_path": "/repo/demo",
            "changed_files_count": 1,
            "changed_files": ["M app.py"],
            "final_message_preview": "done",
        },
    )
    message = _dispatch_message(group, envelope, profile_id="reviewer", temporary=True)
    assert "working_path: /repo/demo" in message
    assert "changed_files (1):" in message
    assert "- M app.py" in message


def test_node_execution_end_to_end_triggers_only_when_workspace_files_change(queue_app, monkeypatch, tmp_path: Path):
    _, app, target_path = queue_app
    core = app.state.test_core
    runtime = core.graph_runtime

    repo = tmp_path / "coder_repo"
    _init_git_repo(repo)

    source_dir = Path(target_path).parent.with_name("coder")
    source_dir.mkdir(exist_ok=True)
    source_path = str(source_dir / "config.json")
    Path(source_path).write_text(
        json.dumps(
            {
                "node_id": "coder",
                "graph_id": "work",
                "type_id": "agent_node",
                "working_path": str(repo),
            }
        ),
        encoding="utf-8",
    )
    node_config_service.patch_persistent_fields(target_path, {"type_id": "agent_node"})

    config = default_event_config()
    config["rules"] = {
        "WorkPersisted": {
            "work": {
                "coder": [
                    {
                        "action": ACTION,
                        "target": "node",
                        "only_when_files_changed": True,
                        "params": {
                            "graph_id": "work",
                            "mode": "message",
                            "message": "请审查改动",
                            "include_persisted": True,
                        },
                    }
                ]
            }
        }
    }
    core.runtime_events.registry._active = core.runtime_events.registry.compile(config, strict_sources=True)

    def fake_run(_nodes, _kind, message, _context, *, persist_input):
        prompt = envelope_text(message)
        if "edit file" in prompt:
            (repo / "tracked.py").write_text("print('edited by node')\n", encoding="utf-8")
            return {"message": build_text_envelope("已更新 tracked.py"), "routes": []}
        return {"message": build_text_envelope("仅回答问题，未改文件"), "routes": []}

    monkeypatch.setattr(graph_node_execution, "_run_node_logic_with_routes", fake_run)
    monkeypatch.setattr(runtime_paths, "_get_nodes_dir", lambda: "test-nodes")
    monkeypatch.setattr(runtime, "_ensure_node_runtime_ports", lambda _g, _n, _p, cfg: cfg)

    def run_coder_once(prompt: str) -> None:
        core.graph_api._emit_graph_input("work", {"from_id": "coder", "payload": prompt}, None)
        runner = GraphRunnerState(None, Event(), _GraphRunnerWakeSignal(), GraphExecutor("work"))
        runtime._run_scheduler_batch("work", runner)
        for task in runner.active_tasks.values():
            task.future.result(timeout=10)

    # Turn 1: no file edits -> reviewer node should NOT be triggered.
    run_coder_once("just chat")
    assert not runtime_state_memory_store.snapshot(target_path).get("pending")

    # Turn 2: edits tracked.py -> reviewer node IS triggered with changed_files list.
    run_coder_once("please edit file")
    pending = runtime_state_memory_store.snapshot(target_path)["pending"]
    assert len(pending) == 1
    delivered = envelope_text(pending[0]["payload"])
    assert "请审查改动" in delivered
    assert "changed_files (1):" in delivered
    assert "- M tracked.py" in delivered
    assert "已更新 tracked.py" in delivered
