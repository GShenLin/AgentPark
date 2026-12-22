"""Tests for active-turn takeover (B1.2/B2), unified task contract (D1), MCP Tasks (D2.2), and I4.2 binding."""
from __future__ import annotations

import queue
from types import SimpleNamespace

import anyio
import pytest

from nodes.codex_node.runtime.active_turn import (
    find_in_progress_turn,
    reattach_active_turn,
    verify_disconnected_turn,
)
from nodes.codex_node.runtime.app_server_client import CodexAppServerError
from nodes.codex_node.runtime.live_bridge import CodexLiveBridge
from src.mcp.mcp_tasks import extract_mcp_task_handle, follow_mcp_task_async
from src.runtime_cancellation import CancellationRequested, CancellationSignal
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
                # Stream remaining assistant delta and complete the turn after steer is accepted.
                notifications.put({"method": "item/agentMessage/delta", "params": {"threadId": "thr-1", "turnId": "turn-live", "delta": "world"}})
                notifications.put({"method": "item/completed", "params": {"threadId": "thr-1", "turnId": "turn-live", "item": {"type": "agentMessage", "id": "m1", "text": "Hello world"}}})
                # Late delta on sealed itemId m1 must NOT corrupt either collector final_text or LiveBridge.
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
                "items": [
                    {"type": "agentMessage", "id": "m1", "status": "inProgress", "text": "Hello "},
                ],
            }
        ],
    }

    assert find_in_progress_turn(snapshot)["id"] == "turn-live"
    final_text = reattach_active_turn(
        _FakeClient(),
        "thr-1",
        snapshot,
        text="also check tests",
        error_type=CodexAppServerError,
        event_handler=bridge.handle,
        cancel_source=None,
        consume_user_inputs=None,
    )

    assert final_text == "Hello world"
    structured = bridge.emit_done(final_text)
    assert structured["response"] == "Hello world"
    assert [m for m, _ in rpc_calls] == ["turn/steer"]
    assert all(m != "turn/start" for m, _ in rpc_calls)
    deltas = [e["delta"] for e in events if e["type"] == "node_message_delta"]
    assert deltas == ["Hello ", "world"]


def test_verify_disconnected_turn_never_marks_ambiguous_or_completed_turns_safe_to_retry():
    snapshot = {
        "id": "thr-1",
        "turns": [
            {"id": "t-done", "status": "completed"},
            {"id": "t-running", "status": "inProgress"},
        ],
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
            internal_task_id="local-1",
            tool_name="shell",
            backend="local_thread",
            status="running",
            recoverable_across_restart=True,
        )

    local = build_local_task_metadata(task_id="local-1", tool_name="shell")
    assert local.recoverable_across_restart is False

    ext = build_external_task_metadata(
        internal_task_id="mcp:docs:t1",
        external_task_id="t1",
        tool_name="build",
        backend="mcp_task",
        recoverable_across_restart=True,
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


def test_mcp_tasks_polls_retries_transient_errors_answers_input_and_supports_cancel():
    # 2. Verify top-level MRTR resultType=task handle, malformed handle/result rejection, and dict normalization.
    from nodes.agent_mcp_results import normalize_mcp_call_result
    from src.mcp.mcp_tasks import validate_mcp_tool_result

    mrtr_handle = extract_mcp_task_handle({"resultType": "task", "taskId": " t ", "status": "working", "pollIntervalMs": 50})
    # Opaque taskId preserves whitespace verbatim; alias `id` or numeric `taskId` MUST be rejected.
    assert mrtr_handle is not None and mrtr_handle.task_id == " t "
    for bad_handle in (
        {"resultType": "task", "status": "working"},
        {"resultType": "task", "id": "other", "status": "working"},
        {"task": {"id": "other"}},
        {"resultType": "task", "taskId": 42},
    ):
        with pytest.raises(ValueError, match="taskId"):
            extract_mcp_task_handle(bad_handle)

    # All 5 upstream MRTR valid empty receipts normalize cleanly; invalid payloads including [False] are rejected.
    for valid_receipt in (
        {},
        {"resultType": "complete"},
        {"_meta": {"a": 1}},
        {"content": None, "_meta": {"a": 1}},
        {"resultType": "complete", "_meta": {"a": 1}},
        {"content": []},
    ):
        normalized = validate_mcp_tool_result(valid_receipt, from_task_completed=True)
        assert normalized["content"] == []
    for bad in ({"other": True}, {"resultType": "unknown", "_meta": {}}, {"content": False, "_meta": {}}, {"content": [False]}):
        with pytest.raises(ValueError, match="Malformed MCP tool result"):
            validate_mcp_tool_result(bad, from_task_completed=True)

    # Mismatched, stripped, or missing taskId echoed by tasks/get MUST fail immediately.
    for bad_polled in (
        {"status": "completed", "content": []},
        {"taskId": "t", "status": "completed", "content": []},
        {"taskId": "other", "status": "completed", "content": []},
    ):
        async def bad_poll_rpc(method: str, _params: dict, resp=bad_polled) -> dict:
            return resp if method == "tasks/get" else {}
        with pytest.raises(RuntimeError, match="taskId"):
            anyio.run(lambda: follow_mcp_task_async(bad_poll_rpc, mrtr_handle, server_name="ci", tool_name="run_build"))

    # Outer CancelScope firing while tasks/get is blocked in-flight MUST still send tasks/cancel.
    mid_poll_entered = anyio.Event()
    scope_cancels: list[str] = []

    async def run_outer_cancel_scenario():
        async def blocking_rpc(method: str, params: dict) -> dict:
            if method == "tasks/get":
                mid_poll_entered.set()
                await anyio.sleep(10)
                return {"status": "working"}
            if method == "tasks/cancel":
                scope_cancels.append(params["taskId"])
                return {}
            return {}

        async with anyio.create_task_group() as tg:
            async def runner():
                await follow_mcp_task_async(blocking_rpc, mrtr_handle, server_name="ci", tool_name="run_build")
            async def canceller():
                await mid_poll_entered.wait()
                tg.cancel_scope.cancel()
            tg.start_soon(runner)
            tg.start_soon(canceller)

    anyio.run(run_outer_cancel_scenario)
    assert scope_cancels == [" t "]

    err_norm = normalize_mcp_call_result({"isError": True, "content": [{"type": "text", "text": "task failed"}]})
    assert err_norm.ok is False and "task failed" in err_norm.error
    ok_norm = normalize_mcp_call_result({"content": [{"type": "text", "text": "Build succeeded"}]})
    assert ok_norm.ok is True and "Build succeeded" in ok_norm.model_output()

    # 3. Upstream inputRequests/inputResponses deduplication, strict deadline, and permanent error fail-fast.
    raw_initial = {"task": {"taskId": "task-42", "status": "working", "pollIntervalMs": 50, "statusMessage": "Building"}}
    handle = extract_mcp_task_handle(raw_initial)
    assert handle is not None and handle.task_id == "task-42"

    rpc_log: list[tuple[str, dict]] = []
    progress_log: list[dict] = []
    prompt_calls = []
    poll_step = {"n": 0}

    async def rpc_call(method: str, params: dict) -> dict:
        rpc_log.append((method, dict(params)))
        if method == "tasks/get":
            poll_step["n"] += 1
            if poll_step["n"] == 1:
                raise RuntimeError("transient network hiccup")
            if poll_step["n"] in (2, 3):
                # Poll 3 simulates stale read after tasks/update: same request ID must NOT re-prompt.
                return {
                    "taskId": "task-42",
                    "status": "input_required",
                    "statusMessage": "Need confirmation",
                    "pollIntervalMs": 50,
                    "inputRequests": {"confirm": {"mode": "form"}},
                }
            return {"taskId": "task-42", "status": "completed"}
        if method == "tasks/update":
            assert "inputResponses" in params and "confirm" in params["inputResponses"]
            return {"ok": True}
        if method == "tasks/result":
            return {"content": [{"type": "text", "text": "Build succeeded"}]}
        raise AssertionError(method)

    async def on_input(polled: dict) -> dict:
        prompt_calls.append(polled["inputRequests"])
        return {"inputResponses": {"confirm": {"action": "accept", "content": {"confirmed": True}}}}

    result = anyio.run(
        lambda: follow_mcp_task_async(
            rpc_call,
            handle,
            server_name="ci",
            tool_name="run_build",
            on_progress=progress_log.append,
            on_input_required=on_input,
        )
    )
    assert result == {"content": [{"type": "text", "text": "Build succeeded"}]}
    assert len(prompt_calls) == 1
    assert [m for m, _ in rpc_log] == ["tasks/get", "tasks/get", "tasks/update", "tasks/get", "tasks/get", "tasks/result"]
    assert any(p["status"] == "input_required" for p in progress_log)
    assert progress_log[0]["task_contract"]["backend"] == "mcp_task"
    assert progress_log[0]["task_contract"]["recoverable_across_restart"] is False

    # Permanent JSON-RPC error (-32601) fails immediately on first attempt without retrying.
    perm_calls = []
    class _PermError(RuntimeError):
        code = -32601
    async def perm_rpc(method: str, _params: dict) -> dict:
        perm_calls.append(method)
        raise _PermError("method not found")
    with pytest.raises(RuntimeError, match="permanent error"):
        anyio.run(lambda: follow_mcp_task_async(perm_rpc, handle, server_name="ci", tool_name="run_build"))
    assert perm_calls == ["tasks/get"]

    # Strict deadline bounds slow rpc_call and sends tasks/cancel.
    slow_cancels = []
    async def slow_rpc(method: str, params: dict) -> dict:
        if method == "tasks/cancel":
            slow_cancels.append(params["taskId"])
            return {}
        await anyio.sleep(2.0)
        return {"status": "completed"}
    with pytest.raises(TimeoutError):
        anyio.run(
            lambda: follow_mcp_task_async(
                slow_rpc, handle, server_name="ci", tool_name="run_build", deadline_seconds=0.15
            )
        )
    assert slow_cancels == ["task-42"]

    # Timeout during blocking input callback MUST also send tasks/cancel once.
    input_timeout_cancels = []
    async def input_rpc(method: str, params: dict) -> dict:
        if method == "tasks/get":
            return {"taskId": "task-42", "status": "input_required", "pollIntervalMs": 50, "inputRequests": {"k": {}}}
        if method == "tasks/cancel":
            input_timeout_cancels.append(params["taskId"])
            return {}
        return {}
    async def slow_input(_polled: dict) -> dict:
        await anyio.sleep(2.0)
        return {"inputResponses": {}}
    with pytest.raises(TimeoutError):
        anyio.run(
            lambda: follow_mcp_task_async(
                input_rpc, handle, server_name="ci", tool_name="run_build",
                on_input_required=slow_input, deadline_seconds=0.15,
            )
        )
    assert input_timeout_cancels == ["task-42"]

    # Verify cancellation sends tasks/cancel cleanly.
    cancel = CancellationSignal()
    cancel.set()
    cancel_log: list[tuple[str, dict]] = []

    async def cancel_rpc(method: str, params: dict) -> dict:
        cancel_log.append((method, dict(params)))
        return {}

    with pytest.raises(CancellationRequested):
        anyio.run(
            lambda: follow_mcp_task_async(
                cancel_rpc,
                handle,
                server_name="ci",
                tool_name="run_build",
                cancel_source=cancel,
            )
        )
    assert cancel_log == [("tasks/cancel", {"taskId": "task-42"})]


def test_bind_agent_deferred_context_stays_zero_overhead_until_enabled_and_replaces_on_new_turn(tmp_path):
    class _Agent:
        def __init__(self) -> None:
            self.config = {}
            self.tools = BaseTool(self, prompt_overrides={})

    agent = _Agent()
    bind_agent_runtime_context(agent, AgentRuntimeContext(working_path=str(tmp_path), access_role="developer"))

    # Default run: zero entries, zero extra tools.
    assert bind_agent_deferred_context(agent, ctx={}) == 0
    assert "get_deferred_context" not in agent.tools.function_map

    # Opt-in + caller-supplied entries: binds lazy snapshots and exposes deferred tools.
    plan = SimpleNamespace(tool_names=("read_file",), mcp_server_names=("docs",), knowledge_libraries=())
    count = bind_agent_deferred_context(
        agent,
        ctx={"deferred_context": {"custom_note": "turn-1-note"}},
        capability_plan=plan,
        enabled_by_config=True,
    )
    assert count == 3
    assert "get_deferred_context" in agent.tools.function_map
    keys = {item["key"] for item in deferred_context_for(agent).list_keys()}
    assert keys == {"custom_note", "workspace_environment_details", "runtime_capabilities"}

    # Next turn without deferred context clears stale turn entries and unregisters tools.
    assert bind_agent_deferred_context(agent, ctx={}) == 0
    assert deferred_context_for(agent).list_keys() == []
    assert "get_deferred_context" not in agent.tools.function_map

    # Caller passing custom content revision="r1" with scope="session" MUST succeed while permissions are unchanged.
    bind_agent_runtime_context(
        agent, AgentRuntimeContext(working_path=str(tmp_path), access_role="developer", knowledge_ids=("kb-1",))
    )
    bind_agent_deferred_context(
        agent,
        ctx={"deferred_context": {"sticky_kb": {"value": "secret", "scope": "session", "revision": "r1"}}},
        capability_plan=plan,
    )
    assert deferred_context_for(agent).read("sticky_kb")["content"] == "secret"
    # Revoking knowledge_ids invalidates session-scoped entry IMMEDIATELY at read time (even before rebind).
    bind_agent_runtime_context(
        agent, AgentRuntimeContext(working_path=str(tmp_path), access_role="developer", knowledge_ids=())
    )
    with pytest.raises(KeyError, match="invalidated"):
        deferred_context_for(agent).read("sticky_kb")

    # Third-party tool with same name must NOT be deleted by unregister_deferred_context_tools.
    custom_fn = lambda **kwargs: "third-party"
    agent.tools.function_map["get_deferred_context"] = custom_fn
    bind_agent_deferred_context(agent, ctx={}, capability_plan=plan)
    assert agent.tools.function_map.get("get_deferred_context") is custom_fn


def test_codex_restart_recovery_verifies_exact_turn_and_never_substitutes_other_turns():
    from nodes.codex_node.runtime.active_turn import reconcile_restart_recovery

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
    # Missing target_turn_id must NEVER settle using old turn A or B.
    with pytest.raises(CodexAppServerError, match="no persisted native turn_id"):
        reconcile_restart_recovery(two_turns, target_turn_id="", error_type=CodexAppServerError)
    # Exact match for turn-A must return Answer A, NOT Answer B.
    assert reconcile_restart_recovery(two_turns, target_turn_id="turn-A", error_type=CodexAppServerError) == "Answer A"

    # Empty completed turn-B must NOT fall back to turn-A's text.
    empty_b = {
        "id": "thr-1",
        "turns": [
            {"id": "turn-A", "status": "completed", "items": [{"type": "agentMessage", "id": "mA", "text": "Answer A"}]},
            {"id": "turn-B", "status": "completed", "items": []},
        ],
    }
    with pytest.raises(CodexAppServerError, match="refusing to substitute"):
        reconcile_restart_recovery(empty_b, target_turn_id="turn-B", error_type=CodexAppServerError)
