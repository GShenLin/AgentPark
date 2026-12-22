"""Tests for active-turn takeover (B1.2), restart recovery (B2), A1 capabilities, D1 task contract, and I4.2 binding."""
from __future__ import annotations

import json
import os
import queue
from types import SimpleNamespace

import pytest

from nodes.codex_node.runtime.active_turn import (
    CodexRestartVerificationError,
    find_in_progress_turn,
    reattach_active_turn,
    reconcile_restart_recovery,
    verify_disconnected_turn,
)
from nodes.codex_node.runtime.app_server_client import CodexAppServerError
from nodes.codex_node.runtime.live_bridge import CodexLiveBridge
from nodes.codex_node.runtime.session_manager import CodexSessionManager, CodexSessionSpec
from nodes.codex_node.runtime.thread_state import (
    THREAD_STATE_FILENAME,
    read_active_turn_state,
    write_active_turn_state,
    write_selected_thread_id,
)
from src.runtime_context.agent_runtime_context import AgentRuntimeContext, bind_agent_runtime_context
from src.runtime_context.deferred_context import deferred_context_for
from src.runtime_context.deferred_providers import bind_agent_deferred_context
from src.tool.base_tool import BaseTool
from src.tool.task_contract import (
    UnifiedTaskMetadata,
    build_external_task_metadata,
    build_local_task_metadata,
)
from src.tool.tool_tasks import ToolTaskRegistry
from src.web_backend.restart_pending_messages import build_restart_pending_messages
from src.web_backend.restart_recovery import RestartRecoveryCoordinator


def test_reattach_active_turn_hydrates_unfinished_items_steers_and_never_calls_turn_start():
    rpc_calls: list[tuple[str, dict]] = []
    notifications: queue.Queue = queue.Queue()
    events: list[dict] = []
    bridge = CodexLiveBridge(events.append)

    class _FakeClient:
        _notifications = notifications

        def _raise_if_exited(self):
            return None

        def request(self, method, params, **_kwargs):
            rpc_calls.append((method, dict(params)))
            if method == "turn/steer":
                assert params["expectedTurnId"] == "turn-live"
                notifications.put({"method": "item/agentMessage/delta", "params": {"threadId": "thr-1", "turnId": "turn-live", "delta": "world"}})
                notifications.put({"method": "item/completed", "params": {"threadId": "thr-1", "turnId": "turn-live", "item": {"type": "agentMessage", "id": "m1", "text": "Hello world"}}})
                notifications.put({"method": "item/agentMessage/delta", "params": {"threadId": "thr-1", "turnId": "turn-live", "itemId": "m1", "delta": "LATE"}})
                notifications.put({"method": "turn/completed", "params": {"threadId": "thr-1", "turn": {"id": "turn-live", "status": "completed"}}})
                return {"turnId": "turn-live"}
            raise AssertionError(f"Unexpected RPC {method}")

    snapshot = {
        "id": "thr-1",
        "turns": [
            {
                "id": "turn-live",
                "status": "inProgress",
                "items": [{"type": "agentMessage", "id": "m1", "status": "inProgress", "text": "Hello "}],
            }
        ],
    }

    assert find_in_progress_turn(snapshot)["id"] == "turn-live"
    final_text = reattach_active_turn(
        _FakeClient(), "thr-1", snapshot, text="also check tests",
        error_type=CodexAppServerError, event_handler=bridge.handle,
        cancel_source=None, consume_user_inputs=None,
    )

    assert final_text == "Hello world"
    structured = bridge.emit_done(final_text)
    assert structured["response"] == "Hello world"
    assert [m for m, _ in rpc_calls] == ["turn/steer"]
    deltas = [e["delta"] for e in events if e["type"] == "node_message_delta"]
    assert deltas == ["Hello ", "world"]


def test_verify_disconnected_turn_never_marks_ambiguous_or_completed_turns_safe_to_retry():
    snapshot = {
        "id": "thr-1",
        "turns": [{"id": "t-done", "status": "completed"}, {"id": "t-running", "status": "inProgress"}],
    }
    done = verify_disconnected_turn(snapshot, "t-done")
    assert done["status"] == "completed" and done["safe_to_retry"] is False

    running = verify_disconnected_turn(snapshot, "t-running")
    assert running["status"] == "in_progress" and running["safe_to_retry"] is False

    missing = verify_disconnected_turn(snapshot, "t-unknown")
    assert missing["status"] == "unknown_unverified" and missing["safe_to_retry"] is False


def test_unified_task_contract_enforces_restart_boundaries_and_tool_task_snapshot():
    with pytest.raises(ValueError, match="cannot claim recoverable_across_restart=True"):
        UnifiedTaskMetadata(
            internal_task_id="local-1", tool_name="shell", backend="local_thread",
            status="running", recoverable_across_restart=True,
        )

    local = build_local_task_metadata(task_id="local-1", tool_name="shell")
    assert local.recoverable_across_restart is False

    ext = build_external_task_metadata(
        internal_task_id="mcp:docs:t1", external_task_id="t1",
        tool_name="build", backend="mcp_task", recoverable_across_restart=True,
    )
    assert ext.recoverable_across_restart is True

    import threading
    gate = threading.Event()
    registry = ToolTaskRegistry()
    task = registry.start(tool_name="slow_op", agent=None, cancel_source=None, operation=lambda: (gate.wait(5), "ok")[1])
    try:
        snap = task.snapshot()
        assert snap.status == "running"
        assert snap.result["task_contract"]["backend"] == "local_thread"
        assert snap.result["task_contract"]["recoverable_across_restart"] is False
    finally:
        gate.set()
        registry.close()


def test_bind_agent_deferred_context_stays_zero_overhead_until_enabled_and_replaces_on_new_turn(tmp_path):
    class _Agent:
        def __init__(self) -> None:
            self.config = {}
            self.tools = BaseTool(self, prompt_overrides={})

    agent = _Agent()
    bind_agent_runtime_context(agent, AgentRuntimeContext(working_path=str(tmp_path), access_role="developer"))

    assert bind_agent_deferred_context(agent, ctx={}) == 0
    assert "get_deferred_context" not in agent.tools.function_map

    plan = SimpleNamespace(tool_names=("read_file",), mcp_server_names=("docs",), knowledge_libraries=())
    count = bind_agent_deferred_context(
        agent, ctx={"deferred_context": {"custom_note": "turn-1-note"}},
        capability_plan=plan, enabled_by_config=True,
    )
    assert count == 3
    assert "get_deferred_context" in agent.tools.function_map
    keys = {item["key"] for item in deferred_context_for(agent).list_keys()}
    assert keys == {"custom_note", "workspace_environment_details", "runtime_capabilities"}

    assert bind_agent_deferred_context(agent, ctx={}) == 0
    assert deferred_context_for(agent).list_keys() == []
    assert "get_deferred_context" not in agent.tools.function_map

    bind_agent_runtime_context(
        agent, AgentRuntimeContext(working_path=str(tmp_path), access_role="developer", knowledge_ids=("kb-1",))
    )
    bind_agent_deferred_context(
        agent,
        ctx={"deferred_context": {"sticky_kb": {"value": "secret", "scope": "session", "revision": "r1"}}},
        capability_plan=plan,
    )
    assert deferred_context_for(agent).read("sticky_kb")["content"] == "secret"
    bind_agent_runtime_context(
        agent, AgentRuntimeContext(working_path=str(tmp_path), access_role="developer", knowledge_ids=())
    )
    with pytest.raises(KeyError, match="invalidated"):
        deferred_context_for(agent).read("sticky_kb")

    custom_fn = lambda **kwargs: "third-party"
    agent.tools.function_map["get_deferred_context"] = custom_fn
    bind_agent_deferred_context(agent, ctx={}, capability_plan=plan)
    assert agent.tools.function_map.get("get_deferred_context") is custom_fn


def test_codex_restart_recovery_verifies_exact_turn_and_never_substitutes_other_turns():
    in_progress_thread = {"id": "thr-1", "turns": [{"id": "turn-1", "status": "inProgress", "items": []}]}
    with pytest.raises(CodexAppServerError, match="refused automatic replay"):
        reconcile_restart_recovery(in_progress_thread, target_turn_id="turn-1", error_type=CodexAppServerError)

    two_turns = {
        "id": "thr-1",
        "turns": [
            {"id": "turn-A", "status": "completed", "items": [{"type": "agentMessage", "id": "mA", "text": "Answer A"}]},
            {"id": "turn-B", "status": "completed", "items": [{"type": "agentMessage", "id": "mB", "text": "Answer B"}]},
        ],
    }
    with pytest.raises(CodexAppServerError, match="no persisted native turn_id"):
        reconcile_restart_recovery(two_turns, target_turn_id="", error_type=CodexAppServerError)
    assert reconcile_restart_recovery(two_turns, target_turn_id="turn-A", error_type=CodexAppServerError) == "Answer A"

    with pytest.raises(CodexAppServerError, match="thread mismatch"):
        reconcile_restart_recovery(
            two_turns, target_turn_id="turn-A", expected_thread_id="thr-other", error_type=CodexAppServerError
        )

    empty_b = {
        "id": "thr-1",
        "turns": [
            {"id": "turn-A", "status": "completed", "items": [{"type": "agentMessage", "id": "mA", "text": "Answer A"}]},
            {"id": "turn-B", "status": "completed", "items": []},
        ],
    }
    with pytest.raises(CodexAppServerError, match="refusing to substitute"):
        reconcile_restart_recovery(empty_b, target_turn_id="turn-B", error_type=CodexAppServerError)


def test_codex_restart_recovery_end_to_end_persists_turn_id_and_preserves_unverified_checkpoint(tmp_path):
    node_dir = tmp_path / "graphs" / "g1" / "codex_1"
    node_dir.mkdir(parents=True)
    config_path = str(node_dir / "config.json")
    (node_dir / "config.json").write_text(json.dumps({"node_id": "codex_1", "type_id": "codex_node"}), encoding="utf-8")
    state_path = str(node_dir / THREAD_STATE_FILENAME)

    # 1. Persist active_turn_id; re-writing the same thread_id on resume must preserve active_turn_id.
    write_active_turn_state(state_path, thread_id="thr-9", turn_id="turn-99", trace_id="trace-99")
    write_selected_thread_id(state_path, "thr-9")
    assert read_active_turn_state(state_path) == {
        "thread_id": "thr-9", "active_turn_id": "turn-99", "active_trace_id": "trace-99",
    }

    # 2. build_restart_pending_messages attaches native IDs only on matching trace_id.
    tag = {"restart_id": "rst-1", "graph_id": "g1", "node_id": "codex_1", "node_type_id": "codex_node"}
    checkpoint = {
        "schema_version": 1, "restart_id": "rst-1", "created_at": "2026-01-01T00:00:00+00:00",
        "graph_id": "g1", "node_id": "codex_1", "node_type_id": "codex_node",
        "runtime_state": {"inflight": {"trace_id": "trace-99", "payload": "hi", "session_id": "default"}},
    }
    pending = build_restart_pending_messages(config_path, tag, checkpoint, ["default"], {"pending": []}, "owner-2")
    assert pending[0]["_restart_recovery"]["native_thread_id"] == "thr-9"
    assert pending[0]["_restart_recovery"]["native_turn_id"] == "turn-99"

    checkpoint_mismatch = {
        **checkpoint,
        "runtime_state": {"inflight": {"trace_id": "trace-other", "payload": "hi", "session_id": "default"}},
    }
    pending_mismatch = build_restart_pending_messages(
        config_path, tag, checkpoint_mismatch, ["default"], {"pending": []}, "owner-2"
    )
    assert "native_turn_id" not in pending_mismatch[0]["_restart_recovery"]

    # 3. SessionManager preserves active_turn_id on mid-turn crash, raises CodexRestartVerificationError on inProgress,
    #    and clears active_turn_id once verified completed.
    class _FakeGateway:
        def register(self, _provider, *, model=None):
            return SimpleNamespace(token="tok", base_url="http://127.0.0.1:1")

        def release(self, _token):
            return None

        def observe_requests(self, _token, _handler):
            from contextlib import nullcontext
            return nullcontext()

    snapshots = {
        "in_progress": {"id": "thr-9", "turns": [{"id": "turn-99", "status": "inProgress", "items": []}]},
        "completed": {"id": "thr-9", "turns": [{"id": "turn-99", "status": "completed", "items": [{"type": "agentMessage", "id": "m99", "text": "Settled 99"}]}]},
    }
    mode = {"current": "crash"}

    class _FakeClient:
        def is_alive(self):
            return True

        def close(self):
            return None

        def request(self, method, _params, **_kwargs):
            if method == "model/list":
                return {"data": [{"id": "gpt-5", "isDefault": True}], "nextCursor": None}
            return {}

        def start_thread(self, **_kwargs):
            return "thr-9"

        def read_thread(self, _tid):
            return snapshots[mode["current"]]

        def run_turn(self, _tid, _text, *, on_turn_started=None, **_kwargs):
            if on_turn_started is not None:
                on_turn_started("turn-99")
            if mode["current"] == "crash":
                raise CodexAppServerError("process died mid-turn")
            return "Normal reply"

    manager = CodexSessionManager(gateway=_FakeGateway(), client_factory=lambda _cmd, **_kw: _FakeClient())
    spec = CodexSessionSpec(
        session_key="k1", provider_id="p1", model="gpt-5", command="codex",
        cwd=str(tmp_path), sandbox="workspace-write", state_path=state_path,
    )
    with pytest.raises(CodexAppServerError, match="died mid-turn"):
        manager.run_turn(spec, "hi", trace_id="trace-99")
    assert read_active_turn_state(state_path)["active_turn_id"] == "turn-99"

    mode["current"] = "in_progress"
    with pytest.raises(CodexRestartVerificationError) as exc_info:
        manager.run_turn(spec, "hi", restart_recovery=pending[0]["_restart_recovery"])
    assert exc_info.value.preserve_restart_checkpoint is True
    assert exc_info.value.evidence["status"] == "in_progress"
    assert read_active_turn_state(state_path)["active_turn_id"] == "turn-99"

    mode["current"] = "completed"
    assert manager.run_turn(spec, "hi", restart_recovery=pending[0]["_restart_recovery"]) == "Settled 99"
    # active_turn_id stays preserved until finalize_node_turn persists output (cleared by complete_codex_restart_recovery).
    assert read_active_turn_state(state_path)["active_turn_id"] == "turn-99"

    # 4. RestartRecoveryCoordinator preserves checkpoint & skips 'needs_verification' on subsequent recovery.
    cache_dir = tmp_path / "cache"
    core = SimpleNamespace(runtime_owner_id="owner-2", graph_runtime=SimpleNamespace())
    coord = RestartRecoveryCoordinator(core, cache_dir=str(cache_dir), graphs_dir=str(tmp_path / "graphs"))
    state_file = cache_dir / "restart" / "state" / "rst-1_g1_codex_1.json"
    tag_file = cache_dir / "restart" / "g1_codex_1.json"
    state_file.parent.mkdir(parents=True)
    state_file.write_text(json.dumps(checkpoint), encoding="utf-8")
    tag_file.write_text(
        json.dumps({
            "schema_version": 1, "kind": "agentpark_restart_tag", "restart_id": "rst-1",
            "graph_id": "g1", "node_id": "codex_1", "node_type_id": "codex_node",
            "status": "claimed", "state_path": "state/rst-1_g1_codex_1.json",
            "config_relative_path": "g1/codex_1/config.json",
        }),
        encoding="utf-8",
    )
    marked = coord.mark_node_recovery_needs_verification(
        {"restart_id": "rst-1", "graph_id": "g1", "node_id": "codex_1", "session_id": "default"},
        reason="turn still in progress",
        evidence={"turn_id": "turn-99"},
    )
    assert marked["matched"] is True and marked["preserved"] is True and marked["restart_id"] == "rst-1"
    assert os.path.isfile(marked["record_path"])
    records = coord.list_needs_verification_records()
    assert len(records) == 1
    assert records[0]["status"] == "needs_verification"
    assert records[0]["verification_evidence"] == {"turn_id": "turn-99"}
    assert records[0]["checkpoint_snapshot"]["restart_id"] == "rst-1"

    res = coord.recover_pending_nodes()
    assert res["ok"] is True and res["recovered"] == 0 and res["completed_cleaned"] == 0
    assert len(coord.list_needs_verification_records()) == 1


def test_codex_session_manager_inspect_capabilities_caches_and_invalidates():
    calls: list[dict] = []

    class _FakeCatalogClient:
        def is_alive(self):
            return True

        def close(self):
            return None

        def request(self, method, params, **_kwargs):
            calls.append({"method": method, "params": dict(params)})
            if method == "model/list":
                return {"data": [{"id": "gpt-5", "isDefault": True}], "nextCursor": None}
            return {"states": [["guardian_approval", "beta", True, False]], "nextCursor": None}

    manager = CodexSessionManager(gateway=SimpleNamespace(), client_factory=lambda _cmd: _FakeCatalogClient())
    caps1 = manager.inspect_capabilities("codex", cli_version="1.0", workspace_key="ws-a")
    caps2 = manager.inspect_capabilities("codex", cli_version="1.0", workspace_key="ws-a")
    assert caps1 is caps2 and caps1.experimental_features[0]["name"] == "guardian_approval"
    assert caps1.experimental_features[0]["enabled"] is True
    assert len([c for c in calls if c["method"] == "experimentalFeature/list"]) == 1

    manager.inspect_capabilities("codex", cli_version="1.0", workspace_key="ws-b")
    assert len([c for c in calls if c["method"] == "experimentalFeature/list"]) == 2

    manager.invalidate_capabilities(command="codex")
    manager.inspect_capabilities("codex", cli_version="1.0", workspace_key="ws-a")
    assert len([c for c in calls if c["method"] == "experimentalFeature/list"]) == 3
