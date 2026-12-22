"""Tests for MCP Tasks protocol (D2.2): dialect negotiation, strict validation, cancellation, and WebUI input bridge."""
from __future__ import annotations

from types import SimpleNamespace

import anyio
import mcp.types as mcp_types
import pytest
from mcp.client.session import ClientSession
from mcp.shared.message import SessionMessage

from nodes.agent_mcp_loader import McpServerDefinition
from nodes.agent_mcp_results import normalize_mcp_call_result
from nodes.agent_mcp_runtime import McpServerClient
from src.mcp.mcp_task_input import build_mcp_task_input_handler, mcp_task_input_handler_for_agent
from src.mcp.mcp_tasks import (
    CLIENT_CAPABILITIES_META_KEY,
    RELATED_TASK_META_KEY,
    TASKS_EXTENSION_ID,
    build_task_call_params,
    detect_mcp_task_dialect,
    extract_mcp_task_handle,
    extract_tool_task_support,
    follow_mcp_task_async,
    validate_mcp_tool_result,
)
from src.runtime_cancellation import CancellationRequested, CancellationSignal
from src.runtime_context.agent_runtime_context import AgentRuntimeContext, bind_agent_runtime_context
from src.user_interaction_store import close_pending_interaction, list_interaction_requests, submit_interaction_response


def test_mcp_tasks_opaque_ids_validation_polling_input_dedup_timeout_and_cancel():
    mrtr_handle = extract_mcp_task_handle({"resultType": "task", "taskId": " t ", "status": "working", "pollIntervalMs": 50})
    assert mrtr_handle is not None and mrtr_handle.task_id == " t "
    for bad_handle in (
        {"resultType": "task", "status": "working"},
        {"resultType": "task", "id": "other", "status": "working"},
        {"task": {"id": "other"}},
        {"resultType": "task", "taskId": 42},
    ):
        with pytest.raises(ValueError, match="taskId"):
            extract_mcp_task_handle(bad_handle)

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

    for bad_polled in (
        {"status": "completed", "content": []},
        {"taskId": "t", "status": "completed", "content": []},
        {"taskId": "other", "status": "completed", "content": []},
    ):
        async def bad_poll_rpc(method: str, _params: dict, resp=bad_polled) -> dict:
            return resp if method == "tasks/get" else {}
        with pytest.raises(RuntimeError, match="taskId"):
            anyio.run(lambda: follow_mcp_task_async(bad_poll_rpc, mrtr_handle, server_name="ci", tool_name="run_build"))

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

    handle = extract_mcp_task_handle({"task": {"taskId": "task-42", "status": "working", "pollIntervalMs": 50, "statusMessage": "Building"}})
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
                return {
                    "taskId": "task-42", "status": "input_required", "statusMessage": "Need confirmation",
                    "pollIntervalMs": 50, "inputRequests": {"confirm": {"mode": "form"}},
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
            rpc_call, handle, server_name="ci", tool_name="run_build",
            on_progress=progress_log.append, on_input_required=on_input,
        )
    )
    assert result == {"content": [{"type": "text", "text": "Build succeeded"}]}
    assert len(prompt_calls) == 1
    assert [m for m, _ in rpc_log] == ["tasks/get", "tasks/get", "tasks/update", "tasks/get", "tasks/get", "tasks/result"]
    assert any(p["status"] == "input_required" for p in progress_log)
    assert progress_log[0]["task_contract"]["backend"] == "mcp_task"
    assert progress_log[0]["task_contract"]["recoverable_across_restart"] is False

    perm_calls = []
    class _PermError(RuntimeError):
        code = -32601
    async def perm_rpc(method: str, _params: dict) -> dict:
        perm_calls.append(method)
        raise _PermError("method not found")
    with pytest.raises(RuntimeError, match="permanent error"):
        anyio.run(lambda: follow_mcp_task_async(perm_rpc, handle, server_name="ci", tool_name="run_build"))
    assert perm_calls == ["tasks/get"]

    slow_cancels = []
    async def slow_rpc(method: str, params: dict) -> dict:
        if method == "tasks/cancel":
            slow_cancels.append(params["taskId"])
            return {}
        await anyio.sleep(2.0)
        return {"status": "completed"}
    with pytest.raises(TimeoutError):
        anyio.run(lambda: follow_mcp_task_async(slow_rpc, handle, server_name="ci", tool_name="run_build", deadline_seconds=0.15))
    assert slow_cancels == ["task-42"]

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

    cancel = CancellationSignal()
    cancel.set()
    cancel_log: list[tuple[str, dict]] = []
    async def cancel_rpc(method: str, params: dict) -> dict:
        cancel_log.append((method, dict(params)))
        return {}
    with pytest.raises(CancellationRequested):
        anyio.run(lambda: follow_mcp_task_async(cancel_rpc, handle, server_name="ci", tool_name="run_build", cancel_source=cancel))
    assert cancel_log == [("tasks/cancel", {"taskId": "task-42"})]


def test_mcp_task_dialect_negotiation_and_real_client_session_sdk_vs_mrtr():
    assert detect_mcp_task_dialect({"capabilities": {"extensions": {TASKS_EXTENSION_ID: {}}}}) == "mrtr"
    assert detect_mcp_task_dialect({"capabilities": {"tasks": {}}}) == "sdk"
    assert detect_mcp_task_dialect({"capabilities": {"tools": {}}}) == "none"

    mrtr_params = build_task_call_params("build", {"x": 1}, dialect="mrtr", enable_elicitation=True)
    assert mrtr_params["_meta"][CLIENT_CAPABILITIES_META_KEY]["extensions"] == {TASKS_EXTENSION_ID: {}}
    assert mrtr_params["_meta"][CLIENT_CAPABILITIES_META_KEY]["elicitation"] == {}
    assert "task" not in mrtr_params

    sdk_req = build_task_call_params("build", {"x": 1}, dialect="sdk", task_support="required")
    assert sdk_req["task"]["ttl"] >= 1000
    assert "_meta" not in sdk_req

    sdk_plain = build_task_call_params("build", {"x": 1}, dialect="sdk", task_support="")
    assert "task" not in sdk_plain

    tool_obj = mcp_types.Tool(
        name="deploy", inputSchema={"type": "object", "properties": {}},
        execution=mcp_types.ToolExecution(taskSupport="required"),
    )
    assert extract_tool_task_support(tool_obj) == "required"

    async def run_real_session_test(mode: str):
        c2s_send, c2s_recv = anyio.create_memory_object_stream(16)
        s2c_send, s2c_recv = anyio.create_memory_object_stream(16)
        seen_requests: list[tuple[str, dict]] = []

        async def server_loop():
            async with c2s_recv, s2c_send:
                async for msg in c2s_recv:
                    req = msg.message.root
                    if not isinstance(req, mcp_types.JSONRPCRequest):
                        continue
                    seen_requests.append((req.method, dict(req.params or {})))
                    if req.method == "initialize":
                        caps = (
                            {"tools": {}, "extensions": {TASKS_EXTENSION_ID: {}}}
                            if mode == "mrtr"
                            else {"tools": {}, "tasks": {"requests": {"tools": {"call": {}}}, "cancel": {}}}
                        )
                        res = {
                            "protocolVersion": "2025-11-25",
                            "capabilities": caps,
                            "serverInfo": {"name": "mock", "version": "1.0"},
                        }
                    elif req.method == "tools/call":
                        if mode == "mrtr":
                            res = {"resultType": "task", "taskId": "mrtr-1", "status": "working", "pollIntervalMs": 50}
                        else:
                            assert isinstance((req.params or {}).get("task"), dict)
                            res = {"task": {"taskId": "sdk-1", "status": "working", "pollIntervalMs": 50}}
                    elif req.method == "tasks/get":
                        if mode == "mrtr":
                            assert CLIENT_CAPABILITIES_META_KEY in ((req.params or {}).get("_meta") or {})
                            res = {"taskId": "mrtr-1", "status": "completed", "result": {}}
                        else:
                            res = {"taskId": "sdk-1", "status": "completed"}
                    elif req.method == "tasks/result":
                        res = {
                            "content": [{"type": "text", "text": "SDK OK"}],
                            "_meta": {RELATED_TASK_META_KEY: {"taskId": "sdk-1"}},
                        }
                    else:
                        raise AssertionError(req.method)
                    reply = mcp_types.JSONRPCMessage(
                        mcp_types.JSONRPCResponse(jsonrpc="2.0", id=req.id, result=res)
                    )
                    await s2c_send.send(SessionMessage(reply))

        client = McpServerClient(McpServerDefinition(name="demo", label="Demo", config={"transport": "stdio", "command": "x"}))

        async def fake_with_session(op, *, tool_execution=False):
            async with anyio.create_task_group() as tg:
                tg.start_soon(server_loop)
                async with c2s_send, s2c_recv:
                    async with ClientSession(s2c_recv, c2s_send) as session:
                        init = await session.initialize()
                        out = await op(session, init)
                tg.cancel_scope.cancel()
            return out

        client._with_session = fake_with_session
        result = await client._call_tool_async("deploy", {"env": "prod"}, task_support="required")
        return result, seen_requests

    sdk_res, sdk_reqs = anyio.run(lambda: run_real_session_test("sdk"))
    assert sdk_res.ok is True and "SDK OK" in sdk_res.model_output()
    assert [m for m, _ in sdk_reqs] == ["initialize", "tools/call", "tasks/get", "tasks/result"]

    mrtr_res, mrtr_reqs = anyio.run(lambda: run_real_session_test("mrtr"))
    assert mrtr_res.ok is True
    assert [m for m, _ in mrtr_reqs] == ["initialize", "tools/call", "tasks/get"]


def test_mcp_task_webui_input_bridge_accepts_and_fails_closed(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTPARK_MEMORIES_ROOT", str(tmp_path))

    assert mcp_task_input_handler_for_agent(None, server_name="ci", tool_name="deploy") is None
    agent = SimpleNamespace(config={})
    bind_agent_runtime_context(agent, AgentRuntimeContext(graph_id="g1", node_id="n1"))
    assert callable(mcp_task_input_handler_for_agent(agent, server_name="ci", tool_name="deploy"))

    handler = build_mcp_task_input_handler(
        server_name="ci", tool_name="deploy", graph_id="g1", node_id="n1", timeout_sec=5,
    )

    async def run_accept_case():
        result_box = {}
        async with anyio.create_task_group() as tg:
            async def run_handler():
                result_box["out"] = await handler(
                    {"statusMessage": "Confirm deploy", "inputRequests": {"confirm": {"mode": "form"}}}
                )

            async def answer_ui():
                while True:
                    pending = list_interaction_requests("pending")
                    if pending:
                        submit_interaction_response(
                            pending[0]["id"],
                            {"values": {"action_0": "accept", "content_0": '{"confirmed": true}'}, "files": {}},
                        )
                        return
                    await anyio.sleep(0.05)

            tg.start_soon(run_handler)
            tg.start_soon(answer_ui)
        return result_box["out"]

    accepted = anyio.run(run_accept_case)
    assert accepted == {"inputResponses": {"confirm": {"action": "accept", "content": {"confirmed": True}}}}

    async def run_cancelled_case():
        result_box = {}
        async with anyio.create_task_group() as tg:
            async def run_handler():
                result_box["out"] = await handler(
                    {"statusMessage": "Confirm deploy", "inputRequests": {"confirm": {"mode": "form"}}}
                )

            async def cancel_ui():
                while True:
                    pending = list_interaction_requests("pending")
                    if pending:
                        close_pending_interaction(pending[0]["id"], "user dismissed")
                        return
                    await anyio.sleep(0.05)

            tg.start_soon(run_handler)
            tg.start_soon(cancel_ui)
        return result_box["out"]

    declined = anyio.run(run_cancelled_case)
    assert declined == {"inputResponses": {"confirm": {"action": "decline"}}}

    # Generic input_required declined -> raises CancellationRequested -> follow_mcp_task_async sends tasks/cancel.
    cancels: list[str] = []

    async def run_generic_decline_cancels_task():
        handle = extract_mcp_task_handle({"resultType": "task", "taskId": "t-gen", "pollIntervalMs": 50})

        async def rpc(method: str, params: dict) -> dict:
            if method == "tasks/get":
                return {"taskId": "t-gen", "status": "input_required", "statusMessage": "Need token", "pollIntervalMs": 50}
            if method == "tasks/cancel":
                cancels.append(params["taskId"])
                return {}
            return {}

        async with anyio.create_task_group() as tg:
            async def runner():
                with pytest.raises(CancellationRequested):
                    await follow_mcp_task_async(
                        rpc, handle, server_name="ci", tool_name="deploy", on_input_required=handler
                    )

            async def decline_ui():
                while True:
                    pending = list_interaction_requests("pending")
                    if pending:
                        submit_interaction_response(
                            pending[0]["id"], {"values": {"action": "decline", "content": ""}, "files": {}}
                        )
                        return
                    await anyio.sleep(0.05)

            tg.start_soon(runner)
            tg.start_soon(decline_ui)

    anyio.run(run_generic_decline_cancels_task)
    assert cancels == ["t-gen"]
