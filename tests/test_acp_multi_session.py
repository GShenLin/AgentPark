"""Tests for isolated per-session multi-session support on ACP agent nodes."""
from __future__ import annotations

from contextlib import contextmanager
import json
from pathlib import Path
from types import SimpleNamespace
import time

import pytest
from fastapi.testclient import TestClient

from nodes.acp_agent_node import Node as AcpNode
from src.harness.config import load_cli_request
from src.harness.contracts import HarnessContext, HarnessResult
from src.harness.memory_reset import clear_harness_memory
from src.harness.process_manager import HarnessProcesses, MAX_RESIDENT_SESSION_PROCESSES_PER_NODE
from src.web_backend.node_session_copy import copy_session
from src.node_storage.node_session_store import DEFAULT_SESSION_ID, session_directory


@contextmanager
def _noop_lease(_name: str):
    yield


def test_acp_session_crud_copy_rejected_and_archive_reclaims_process(tmp_path, monkeypatch):
    import src.access_policy as access_policy
    import src.web_backend as backend
    from src.node_storage import runtime_paths
    from src.web_backend.graph_runner_runtime import GraphRunnerRuntime

    monkeypatch.setattr(runtime_paths, "_get_graphs_dir", lambda: str(tmp_path / "memories"))
    monkeypatch.setattr(runtime_paths, "_get_runtime_root", lambda: str(tmp_path))
    monkeypatch.setattr(access_policy, "get_workspace_root", lambda: str(tmp_path))
    monkeypatch.setattr(GraphRunnerRuntime, "_ensure_graph_runner", lambda *args: None)
    monkeypatch.setattr(GraphRunnerRuntime, "_wake_graph_runner", lambda *args: None)
    (tmp_path / "memories" / "default").mkdir(parents=True, exist_ok=True)
    (tmp_path / "memories" / "default" / "config.json").write_text(
        json.dumps({"id": "default", "name": "Default", "output_routes": {}}),
        encoding="utf-8",
    )

    client = TestClient(backend.create_app(), client=("127.0.0.1", 12345))
    node_id = "acp-multi"
    created = client.post("/api/nodes/instances", json={
        "node_id": node_id, "type_id": "acp_agent_node", "graph_id": "default",
        "ui": {"grid_x": 0, "grid_y": 0},
    })
    assert created.status_code == 200, created.text
    node_dir = tmp_path / "memories" / "default" / node_id
    config_path = str(node_dir / "config.json")

    listed = client.get(f"/api/nodes/instances/{node_id}/sessions?graph_id=default")
    assert listed.status_code == 200
    assert [row["id"] for row in listed.json()["sessions"]] == [DEFAULT_SESSION_ID]

    new_resp = client.post(f"/api/nodes/instances/{node_id}/sessions?graph_id=default", json={"title": "Second"})
    assert new_resp.status_code == 200
    sid = new_resp.json()["id"]

    copy_resp = client.post(f"/api/nodes/instances/{node_id}/sessions/{sid}/copy?graph_id=default")
    assert copy_resp.status_code == 200
    copied_id = copy_resp.json()["id"]
    assert copied_id != sid

    # When an active native session exists and target lacks session/fork, copy returns 422.
    config_file = Path(config_path)
    config = json.loads(config_file.read_text(encoding="utf-8"))
    config["acp_config"] = {"target": "antigravity", "selections": {}}
    config_file.write_text(json.dumps(config), encoding="utf-8")
    # Hash-resolved state dir: invoke load_cli_request to locate exact path.
    req = load_cli_request("acp_agent", HarnessContext(config_path, str(session_directory(config_path, sid)), {"access_role": "developer"}))
    req.state_dir.mkdir(parents=True, exist_ok=True)
    (req.state_dir / "session.json").write_text(json.dumps({"session_id": "native-1", "cwd": req.cwd}), encoding="utf-8")

    class _NoForkClient:
        def __init__(self, *args, **kwargs):
            pass

        def request(self, method, _params):
            assert method == "initialize"
            return {"protocolVersion": 1, "agentCapabilities": {"loadSession": True}}

        def close(self):
            pass

    monkeypatch.setattr("src.harness.acp_sessions.AcpClient", _NoForkClient)
    monkeypatch.setattr("src.harness.acp_sessions.runtime_lease", _noop_lease)
    monkeypatch.setattr("src.harness.acp_sessions.command_argv", lambda _id: ["stub"])
    no_fork_resp = client.post(f"/api/nodes/instances/{node_id}/sessions/{sid}/copy?graph_id=default")
    assert no_fork_resp.status_code == 422
    from src.harness.acp_sessions import AcpSessionUnsupportedError
    with pytest.raises(AcpSessionUnsupportedError, match="session/fork"):
        copy_session(config_path, {"id": sid, "title": "Second"}, config)

    # Branching from an earlier message on an active native ACP session succeeds via a fresh
    # seeded session, preserving control selections without binding the old native session_id.
    from src.harness.acp_session_state import SESSION_META_FILENAME
    from src.harness.acp_sessions import load_acp_branch_selections
    from src.harness.branch_context import has_branch_context_seed
    from tests.test_node_knowledge_deposit import append_turn

    (req.state_dir / SESSION_META_FILENAME).write_text(json.dumps({
        "target_id": "antigravity",
        "session_id": "native-1",
        "selections": {"model": "gemini-4-neon", "thought_level": "high"},
        "node_selections": {},
        "pending_tools": {"old-tool": {"name": "wait"}},
    }), encoding="utf-8")
    sess_dir_for_branch = session_directory(config_path, sid)
    append_turn(sess_dir_for_branch, 1)
    append_turn(sess_dir_for_branch, 2)
    mid_branch_resp = client.post(
        f"/api/nodes/instances/{node_id}/sessions/{sid}/copy?graph_id=default",
        json={"up_to_message_id": "assistant-1"},
    )
    assert mid_branch_resp.status_code == 200, mid_branch_resp.text
    branched_id = mid_branch_resp.json()["id"]
    assert mid_branch_resp.json()["title"] == "Second（分支）"
    branched_dir = session_directory(config_path, branched_id)
    branched_req = load_cli_request("acp_agent", HarnessContext(config_path, str(branched_dir), {"access_role": "developer"}))
    assert not (branched_req.state_dir / "session.json").exists()
    assert not (branched_req.state_dir / SESSION_META_FILENAME).exists()
    assert load_acp_branch_selections(branched_req.state_dir) == {
        "selections": {"model": "gemini-4-neon", "thought_level": "high"},
        "node_selections": {},
    }
    assert has_branch_context_seed(branched_dir)

    # First turn injects the truncated branch context once, then consumes the seed.
    seen_prompts: list[str] = []

    class _RecordingAdapter:
        def is_alive(self):
            return True

        def prepare(self, context):
            return SimpleNamespace()

        def run(self, text, context):
            seen_prompts.append(text)
            return HarnessResult(text="branched-reply", metadata={})

        def close(self):
            pass

    temp_manager = HarnessProcesses()
    monkeypatch.setattr(HarnessProcesses, "_instance", temp_manager)
    monkeypatch.setattr("src.harness.process_manager.create_adapter", lambda _hid: _RecordingAdapter())
    monkeypatch.setattr("src.harness.install_manager.install_root", lambda hid: tmp_path / "inst-branch" / hid)
    (tmp_path / "inst-branch").mkdir(parents=True, exist_ok=True)
    acp_runner = AcpNode()
    turn_ctx = {
        "node_config_path": config_path,
        "session_id": branched_id,
        "memory_path": str(branched_dir / "memory.md"),
        "messages_path": str(branched_dir / "messages.jsonl"),
        "access_role": "developer",
    }
    acp_runner.on_input({"id": "new-u1", "role": "user", "text": "try option B"}, turn_ctx)
    assert len(seen_prompts) == 1
    assert "<branched_conversation_context>" in seen_prompts[0]
    assert "cats original user 1" in seen_prompts[0]
    assert "cats original assistant 1" in seen_prompts[0]
    assert "cats original user 2" not in seen_prompts[0]
    assert seen_prompts[0].endswith("try option B")
    assert not has_branch_context_seed(branched_dir)

    acp_runner.on_input({"id": "new-u2", "role": "user", "text": "follow up"}, turn_ctx)
    assert seen_prompts[1] == "follow up"

    # Re-branching a seeded session before its first turn carries the seed forward,
    # and clear_harness_memory removes any pending seed file.
    rebranched = copy_session(config_path, {"id": sid, "title": "Second"}, config, up_to_message_id="user-1")
    rebranched_dir = session_directory(config_path, rebranched["id"])
    assert has_branch_context_seed(rebranched_dir)
    copied_seed = copy_session(config_path, rebranched, config)
    copied_seed_dir = session_directory(config_path, copied_seed["id"])
    assert has_branch_context_seed(copied_seed_dir)
    clear_harness_memory(str(copied_seed_dir), config)
    assert not has_branch_context_seed(copied_seed_dir)

    # Register a fake resident process under the session directory and verify archive reclaims it.
    manager = HarnessProcesses.instance()
    sess_dir = session_directory(config_path, sid).resolve()
    forgotten: list[Path] = []
    orig_forget = manager.forget
    monkeypatch.setattr(manager, "forget", lambda d: (forgotten.append(Path(d).resolve()), orig_forget(d)))
    with manager.lock:
        manager.processes[sess_dir] = manager._entry("acp_agent", sess_dir)

    arch_resp = client.patch(
        f"/api/nodes/instances/{node_id}/sessions/{sid}?graph_id=default",
        json={"archived": True},
    )
    assert arch_resp.status_code == 200
    assert sess_dir in forgotten

    unarch_resp = client.patch(
        f"/api/nodes/instances/{node_id}/sessions/{sid}?graph_id=default",
        json={"archived": False},
    )
    assert unarch_resp.status_code == 200


def test_acp_sessions_isolate_state_share_workspace_and_evict_lru(tmp_path, monkeypatch):
    node_dir = tmp_path / "graphs" / "default" / "acp-node"
    node_dir.mkdir(parents=True)
    config_path = node_dir / "config.json"
    config_path.write_text(json.dumps({
        "node_id": "acp-node",
        "type_id": "acp_agent_node",
        "acp_config": {"target": "antigravity", "selections": {}},
        "approval_mode": "interactive",
    }), encoding="utf-8")

    s1_dir = node_dir / "sessions" / ("a" * 32)
    s2_dir = node_dir / "sessions" / ("b" * 32)
    s1_dir.mkdir(parents=True)
    s2_dir.mkdir(parents=True)

    req_default = load_cli_request("acp_agent", HarnessContext(str(config_path), str(node_dir), {"access_role": "developer"}))
    req_s1 = load_cli_request("acp_agent", HarnessContext(str(config_path), str(s1_dir), {"access_role": "developer"}))
    req_s2 = load_cli_request("acp_agent", HarnessContext(str(config_path), str(s2_dir), {"access_role": "developer"}))

    # Default empty working_path shares node workspace, while state_dir is isolated per session.
    assert req_default.cwd == req_s1.cwd == req_s2.cwd
    assert Path(req_default.cwd) == (node_dir / ".harness" / "acp_agent" / "antigravity" / "workspace").resolve()
    assert req_default.state_dir != req_s1.state_dir
    assert req_s1.state_dir != req_s2.state_dir
    assert req_s1.state_dir.is_relative_to(s1_dir.resolve())
    assert req_s2.state_dir.is_relative_to(s2_dir.resolve())

    # Resident ACP session processes stay alive across turns unless group chat.
    class _FakeAdapter:
        def __init__(self):
            self.alive = False

        def is_alive(self):
            return self.alive

        def prepare(self, context):
            self.alive = True
            return SimpleNamespace()

        def run(self, text, context):
            self.alive = True
            return HarnessResult(text=f"reply:{text}", metadata={})

        def close(self):
            self.alive = False

    manager = HarnessProcesses()
    monkeypatch.setattr(HarnessProcesses, "_instance", manager)
    monkeypatch.setattr("src.harness.process_manager.create_adapter", lambda _hid: _FakeAdapter())
    monkeypatch.setattr("src.harness.install_manager.install_root", lambda hid: tmp_path / "inst" / hid)
    (tmp_path / "inst").mkdir(parents=True, exist_ok=True)

    acp_node = AcpNode()
    out1 = acp_node.on_input({"role": "user", "text": "hello-1"}, {
        "node_config_path": str(config_path),
        "session_id": "a" * 32,
        "memory_path": str(s1_dir / "memory.md"),
        "messages_path": str(s1_dir / "messages.jsonl"),
        "access_role": "developer",
    })
    assert out1["display"] == "reply:hello-1"
    assert s1_dir.resolve() in manager.processes
    assert manager.status_tree(node_dir)["state"] == "ready"

    # Evict oldest idle sibling when exceeding MAX_RESIDENT_SESSION_PROCESSES_PER_NODE.
    session_dirs = [node_dir / "sessions" / f"{i:032x}" for i in range(1, MAX_RESIDENT_SESSION_PROCESSES_PER_NODE + 2)]
    for idx, sdir in enumerate(session_dirs):
        sdir.mkdir(parents=True, exist_ok=True)
        acp_node.on_input({"role": "user", "text": f"turn-{idx}"}, {
            "node_config_path": str(config_path),
            "session_id": f"{idx + 1:032x}",
            "memory_path": str(sdir / "memory.md"),
            "messages_path": str(sdir / "messages.jsonl"),
            "access_role": "developer",
        })
        time.sleep(0.002)

    active_session_procs = [p for p in manager.processes if p.parent == (node_dir / "sessions").resolve()]
    assert len(active_session_procs) <= MAX_RESIDENT_SESSION_PROCESSES_PER_NODE
    assert session_dirs[-1].resolve() in manager.processes

    # Clear harness memory removes native ACP state while preserving shared workspace files.
    (Path(req_default.cwd) / "keep.txt").write_text("user-file", encoding="utf-8")
    for sdir_target in (req_default.state_dir, req_s1.state_dir):
        sdir_target.mkdir(parents=True, exist_ok=True)
        (sdir_target / "session.json").write_text('{"session_id":"x"}', encoding="utf-8")
    cleared_default = clear_harness_memory(str(node_dir), {"type_id": "acp_agent_node"})
    cleared_s1 = clear_harness_memory(str(s1_dir), {"type_id": "acp_agent_node"})
    assert str(req_default.state_dir) in cleared_default
    assert str(req_s1.state_dir) in cleared_s1
    assert not req_default.state_dir.exists()
    assert not req_s1.state_dir.exists()
    assert (Path(req_default.cwd) / "keep.txt").read_text(encoding="utf-8") == "user-file"
    assert manager.status_tree(node_dir)["state"] == "stopped"


def test_clearing_archived_default_session_does_not_stop_active_named_session(tmp_path, monkeypatch):
    """Clearing the archived default session must only forget the root process, never sibling sessions."""
    node_dir = tmp_path / "memories" / "default" / "Codex"
    s1_dir = node_dir / "sessions" / ("1" * 32)
    s1_dir.mkdir(parents=True)

    stopped: list[str] = []

    class _FakeAdapter:
        def __init__(self, label: str) -> None:
            self.label = label

        def is_alive(self) -> bool:
            return True

        def close(self) -> None:
            stopped.append(self.label)

    manager = HarnessProcesses()
    from src.harness.process_manager import _Process
    default_key = node_dir.resolve()
    s1_key = s1_dir.resolve()
    manager.processes[default_key] = _Process("acp_agent", _FakeAdapter("default"), state="ready")
    manager.processes[s1_key] = _Process("acp_agent", _FakeAdapter("s1"), state="running")
    monkeypatch.setattr(HarnessProcesses, "_instance", manager)

    clear_harness_memory(str(node_dir), {"type_id": "acp_agent_node"}, include_subsessions=False)

    assert stopped == ["default"]
    assert default_key not in manager.processes
    assert s1_key in manager.processes
    assert manager.processes[s1_key].state == "running"
