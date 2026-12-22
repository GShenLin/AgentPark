"""Real stdio cancellation, strict validation, dialect sub-capabilities, and trusted-identity input bridge tests (D2.2)."""
from __future__ import annotations

import json
import sys
import threading
import time
from types import SimpleNamespace

import anyio
import mcp.types as mcp_types
import pytest
from mcp.client.session import ClientSession
from mcp.shared.message import SessionMessage

from nodes.agent_mcp_loader import McpServerDefinition
from nodes.agent_mcp_runtime import McpServerClient
from src.mcp.mcp_task_input import build_mcp_task_input_handler, mcp_task_input_handler_for_agent
from src.mcp.mcp_tasks import (
    RELATED_TASK_META_KEY,
    TASKS_EXTENSION_ID,
    follow_mcp_task_async,
    inspect_mcp_task_capabilities,
    server_supports_mcp_tasks,
    validate_mcp_tool_result,
)
from src.runtime_cancellation import CancellationRequested, CancellationSignal
from src.runtime_context.agent_runtime_context import AgentRuntimeContext, bind_agent_runtime_context
from src.user_interaction_store import list_interaction_requests, submit_interaction_response


_STDIO_MCP_SERVER_SCRIPT = """
import json, sys, time
log_path = sys.argv[1]
def log(entry):
    with open(log_path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry) + "\\n")
        fh.flush()
def send(obj):
    sys.stdout.write(json.dumps(obj) + "\\n")
    sys.stdout.flush()

blocked_get_id = None
for raw in sys.stdin:
    line = raw.strip()
    if not line:
        continue
    msg = json.loads(line)
    method = msg.get("method")
    req_id = msg.get("id")
    log({"method": method, "params": msg.get("params")})
    if method == "initialize":
        send({
            "jsonrpc": "2.0", "id": req_id,
            "result": {
                "protocolVersion": "2025-11-25",
                "capabilities": {"tools": {}, "tasks": {"requests": {"tools": {"call": {}}}, "cancel": {}}},
                "serverInfo": {"name": "stdio-fixture", "version": "1.0"},
            },
        })
    elif method == "tools/call":
        send({
            "jsonrpc": "2.0", "id": req_id,
            "result": {"task": {"taskId": "stdio-t1", "status": "working", "pollIntervalMs": 50}},
        })
    elif method == "tasks/get":
        blocked_get_id = req_id
    elif method == "tasks/cancel":
        send({"jsonrpc": "2.0", "id": req_id, "result": {"taskId": "stdio-t1", "status": "cancelled"}})
"""


def test_real_stdio_mcp_task_cancellation_delivers_tasks_cancel_over_live_pipe(tmp_path):
    script_path = tmp_path / "mock_mcp_stdio_server.py"
    script_path.write_text(_STDIO_MCP_SERVER_SCRIPT, encoding="utf-8")

    for run_idx in range(2):
        log_path = tmp_path / f"rpc_log_{run_idx}.jsonl"
        server = McpServerDefinition(
            name="stdio-test",
            label="Stdio Test",
            config={"transport": "stdio", "command": sys.executable, "args": [str(script_path), str(log_path)]},
        )
        client = McpServerClient(server)
        cancel = CancellationSignal()

        def trigger_cancel_once_get_arrives() -> None:
            deadline = time.monotonic() + 8.0
            while time.monotonic() < deadline:
                if log_path.is_file():
                    entries = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines() if line.strip()]
                    if any(e.get("method") == "tasks/get" for e in entries):
                        cancel.set()
                        return
                time.sleep(0.03)
            cancel.set()

        watcher = threading.Thread(target=trigger_cancel_once_get_arrives, daemon=True)
        watcher.start()
        try:
            with pytest.raises(CancellationRequested):
                anyio.run(lambda: client._call_tool_with_cancel_async("slow_job", {}, cancel, task_support="required"))
        finally:
            watcher.join(timeout=5)

        entries = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines() if line.strip()]
        methods = [e.get("method") for e in entries]
        assert "tasks/get" in methods
        assert "tasks/cancel" in methods, f"Run {run_idx} missed tasks/cancel; saw {methods}"
        cancel_entry = next(e for e in entries if e.get("method") == "tasks/cancel")
        assert cancel_entry["params"]["taskId"] == "stdio-t1"


def test_mcp_result_validation_rejects_non_objects_malformed_text_and_mismatched_related_task():
    for bad in ([False], False, 123, "hello", None):
        with pytest.raises(ValueError, match="expected a JSON object"):
            validate_mcp_tool_result(bad, from_task_completed=True, dialect="mrtr")

    # Text block missing string 'text' must be rejected.
    with pytest.raises(ValueError, match="string 'text'"):
        validate_mcp_tool_result({"content": [{"type": "text"}]}, from_task_completed=True, dialect="mrtr")

    # SDK completed result MUST NOT normalize empty {} receipt (with or without related-task meta).
    with pytest.raises(ValueError, match="missing required"):
        validate_mcp_tool_result({}, from_task_completed=True, dialect="sdk", expected_task_id="t1")
    with pytest.raises(ValueError, match="content must be a list"):
        validate_mcp_tool_result({"_meta": {RELATED_TASK_META_KEY: {"taskId": "t1"}}}, from_task_completed=True, dialect="sdk", expected_task_id="t1")

    # SDK related-task metadata mismatch MUST be rejected.
    with pytest.raises(ValueError, match="related-task"):
        validate_mcp_tool_result(
            {
                "content": [{"type": "text", "text": "wrong owner"}],
                "_meta": {RELATED_TASK_META_KEY: {"taskId": "other"}},
            },
            from_task_completed=True,
            dialect="sdk",
            expected_task_id="t1",
        )

    # Matching related-task metadata succeeds cleanly.
    ok = validate_mcp_tool_result(
        {
            "content": [{"type": "text", "text": "right owner"}],
            "_meta": {RELATED_TASK_META_KEY: {"taskId": "t1"}},
        },
        from_task_completed=True,
        dialect="sdk",
        expected_task_id="t1",
    )
    assert ok["content"][0]["text"] == "right owner"

    # SDK strict CallToolResult checks: missing content, unknown block, bad resource, bad structuredContent, missing related-task.
    for bad_sdk in (
        {"isError": False, "_meta": {RELATED_TASK_META_KEY: {"taskId": "t1"}}},
        {"content": [{"type": "bogus_block"}], "_meta": {RELATED_TASK_META_KEY: {"taskId": "t1"}}},
        {"content": [{"type": "resource", "resource": {}}], "_meta": {RELATED_TASK_META_KEY: {"taskId": "t1"}}},
        {"content": [], "structuredContent": False, "_meta": {RELATED_TASK_META_KEY: {"taskId": "t1"}}},
        {"content": [{"type": "text", "text": "no meta"}]},
    ):
        with pytest.raises(ValueError, match="Malformed MCP"):
            validate_mcp_tool_result(bad_sdk, from_task_completed=True, dialect="sdk", expected_task_id="t1")

    # MRTR completed without object 'result' MUST fail and NEVER fall back to SDK tasks/result.
    mrtr_calls: list[str] = []
    mrtr_handle = SimpleNamespace(task_id="m1", status="working", poll_interval_seconds=0.05, message="")

    async def mrtr_no_result_rpc(method: str, _params: dict) -> dict:
        mrtr_calls.append(method)
        return {"taskId": "m1", "status": "completed"} if method == "tasks/get" else {"content": []}

    with pytest.raises(ValueError, match="missing object 'result'"):
        anyio.run(lambda: follow_mcp_task_async(mrtr_no_result_rpc, mrtr_handle, server_name="s", tool_name="t", dialect="mrtr"))
    assert mrtr_calls == ["tasks/get"]


def test_sdk_subcapability_branching_required_fail_fast_and_empty_mrtr_input_rejection():
    # SDK server with ONLY tasks.list (no requests.tools.call) must NOT claim task tool-call support.
    list_only = {"capabilities": {"tasks": {"list": {}}}}
    caps = inspect_mcp_task_capabilities(list_only)
    assert caps.dialect == "sdk" and caps.supports_tool_call is False and caps.supports_cancel is False
    assert server_supports_mcp_tasks(list_only) is False

    # Calling a tool with task_support='required' against a server without requests.tools.call fails BEFORE tools/call.
    seen_methods: list[str] = []

    async def run_required_mismatch():
        c2s_send, c2s_recv = anyio.create_memory_object_stream(16)
        s2c_send, s2c_recv = anyio.create_memory_object_stream(16)

        async def server_loop():
            async with c2s_recv, s2c_send:
                async for msg in c2s_recv:
                    req = msg.message.root
                    if not isinstance(req, mcp_types.JSONRPCRequest):
                        continue
                    seen_methods.append(req.method)
                    if req.method == "initialize":
                        res = {
                            "protocolVersion": "2025-11-25",
                            "capabilities": {"tools": {}, "tasks": {"list": {}}},
                            "serverInfo": {"name": "list-only", "version": "1.0"},
                        }
                    else:
                        raise AssertionError(f"Should not send {req.method}")
                    await s2c_send.send(SessionMessage(mcp_types.JSONRPCMessage(mcp_types.JSONRPCResponse(jsonrpc="2.0", id=req.id, result=res))))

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
        await client._call_tool_async("must_task", {}, task_support="required")

    with pytest.raises(RuntimeError, match="requires task execution"):
        anyio.run(run_required_mismatch)
    assert seen_methods == ["initialize"]

    # MRTR empty inputRequests={} MUST fail immediately (never poll forever).
    handle = SimpleNamespace(task_id="mrtr-empty", status="working", poll_interval_seconds=0.05, message="")

    async def empty_reqs_rpc(method: str, _params: dict) -> dict:
        return {"taskId": "mrtr-empty", "status": "input_required", "inputRequests": {}} if method == "tasks/get" else {}

    with pytest.raises(ValueError, match="non-empty object"):
        anyio.run(lambda: follow_mcp_task_async(empty_reqs_rpc, handle, server_name="s", tool_name="t", dialect="mrtr"))

    # SDK input_required without elicitation_callback MUST cancel cleanly and NEVER send tasks/update.
    sdk_rpc_log: list[str] = []

    async def sdk_input_rpc(method: str, _params: dict) -> dict:
        sdk_rpc_log.append(method)
        if method == "tasks/get":
            return {"taskId": "sdk-in", "status": "input_required", "pollIntervalMs": 50}
        return {}

    sdk_handle = SimpleNamespace(task_id="sdk-in", status="working", poll_interval_seconds=0.05, message="")
    res = anyio.run(
        lambda: follow_mcp_task_async(
            sdk_input_rpc, sdk_handle, server_name="s", tool_name="t",
            dialect="sdk", supports_cancel=True, sdk_elicitation_enabled=False,
        )
    )
    assert res["isError"] is True
    assert "tasks/update" not in sdk_rpc_log
    assert "tasks/cancel" in sdk_rpc_log


def test_production_input_bridge_uses_trusted_runtime_context_and_validates_mrtr_schema(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTPARK_MEMORIES_ROOT", str(tmp_path))

    # Unbound agent with only provider/stale config MUST NOT produce a handler.
    stale_only = SimpleNamespace(config={"graph_id": "old-g", "node_id": "old-n", "model": "gpt-5"})
    assert mcp_task_input_handler_for_agent(stale_only, server_name="ci", tool_name="deploy") is None

    # Bound AgentRuntimeContext overrides stale config identity.
    bound_agent = SimpleNamespace(config={"graph_id": "old-g", "node_id": "old-n"})
    bind_agent_runtime_context(bound_agent, AgentRuntimeContext(graph_id="real-g", node_id="real-n"))
    handler = mcp_task_input_handler_for_agent(bound_agent, server_name="ci", tool_name="deploy")
    assert callable(handler)

    # Unsupported MRTR method auto-declines without opening an interaction.
    out_unsupported = anyio.run(
        lambda: handler({"inputRequests": {"bad": {"method": "unknown/method", "params": {}}}})
    )
    assert out_unsupported == {"inputResponses": {"bad": {"action": "decline"}}}
    assert list_interaction_requests("all") == []

    # Valid elicitation/create with required boolean 'confirmed': empty accept fails closed to decline,
    # while valid {"confirmed": true} succeeds AND interaction belongs to real-g / real-n.
    mrtr_req = {
        "inputRequests": {
            "confirm": {
                "method": "elicitation/create",
                "params": {
                    "mode": "form",
                    "message": "Confirm release?",
                    "requestedSchema": {
                        "type": "object",
                        "required": ["confirmed"],
                        "properties": {"confirmed": {"type": "boolean"}},
                    },
                },
            }
        }
    }

    async def run_schema_case(content_text: str):
        box = {}
        seen_agent = {}
        async with anyio.create_task_group() as tg:
            async def call_h():
                box["out"] = await handler(mrtr_req)

            async def answer():
                while True:
                    pending = list_interaction_requests("pending")
                    if pending:
                        seen_agent.update(pending[0]["agent"])
                        submit_interaction_response(
                            pending[0]["id"],
                            {"values": {"action_0": "accept", "content_0": content_text}, "files": {}},
                        )
                        return
                    await anyio.sleep(0.05)

            tg.start_soon(call_h)
            tg.start_soon(answer)
        return box["out"], seen_agent

    bad_out, agent_meta = anyio.run(lambda: run_schema_case(""))
    assert agent_meta["graph_id"] == "real-g" and agent_meta["node_id"] == "real-n"
    assert bad_out == {"inputResponses": {"confirm": {"action": "decline"}}}

    good_out, _ = anyio.run(lambda: run_schema_case('{"confirmed": true}'))
    assert good_out == {"inputResponses": {"confirm": {"action": "accept", "content": {"confirmed": True}}}}

    # Empty spec and requestedSchema=False MUST auto-decline without prompting.
    bad_specs = anyio.run(
        lambda: handler({
            "inputRequests": {
                "empty": {},
                "bad_schema": {"method": "elicitation/create", "params": {"requestedSchema": False}},
            }
        })
    )
    assert bad_specs == {"inputResponses": {"empty": {"action": "decline"}, "bad_schema": {"action": "decline"}}}

    # Enum constraint MUST reject values outside enum=['yes', 'no'] fail-closed.
    enum_req = {
        "inputRequests": {
            "pick": {
                "method": "elicitation/create",
                "params": {
                    "mode": "form",
                    "requestedSchema": {
                        "type": "object",
                        "required": ["choice"],
                        "properties": {"choice": {"type": "string", "enum": ["yes", "no"]}},
                    },
                },
            }
        }
    }

    async def run_enum_case(content_text: str):
        box = {}
        async with anyio.create_task_group() as tg:
            async def call_h():
                box["out"] = await handler(enum_req)

            async def answer():
                while True:
                    pending = list_interaction_requests("pending")
                    if pending:
                        submit_interaction_response(
                            pending[0]["id"], {"values": {"action_0": "accept", "content_0": content_text}, "files": {}}
                        )
                        return
                    await anyio.sleep(0.05)

            tg.start_soon(call_h)
            tg.start_soon(answer)
        return box["out"]

    assert anyio.run(lambda: run_enum_case('{"choice": "other"}')) == {"inputResponses": {"pick": {"action": "decline"}}}
    assert anyio.run(lambda: run_enum_case('{"choice": "yes"}')) == {"inputResponses": {"pick": {"action": "accept", "content": {"choice": "yes"}}}}


def test_real_stdio_initialize_hang_cancels_promptly(tmp_path):
    script = tmp_path / "hang_init_server.py"
    script.write_text("import sys, time\nsys.stdin.readline()\ntime.sleep(30)\n", encoding="utf-8")
    server = McpServerDefinition(
        name="hang-init", label="Hang Init",
        config={"transport": "stdio", "command": sys.executable, "args": [str(script)]},
    )
    client = McpServerClient(server)
    cancel = CancellationSignal()
    timer = threading.Timer(0.2, cancel.set)
    timer.start()
    started = time.monotonic()
    try:
        with pytest.raises(CancellationRequested):
            anyio.run(lambda: client._call_tool_with_cancel_async("any_tool", {}, cancel))
    finally:
        timer.cancel()
    assert time.monotonic() - started < 5.0
