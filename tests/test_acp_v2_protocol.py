"""Tests for ACP v2-first protocol negotiation, v2 runtime lifecycle, and per-tool cancellation."""
from __future__ import annotations

import json
from pathlib import Path
import sys
import threading
import time
from types import SimpleNamespace

from fastapi import HTTPException
import pytest

from src.harness.acp_client import AcpClient, AcpRemoteError
from src.harness.acp_controls import apply_control_value, controls, initialize
from src.harness.acp_events import AcpEvents
from src.harness.acp_permission import permission_outcome
from src.harness.acp_protocol import (
    ACP_PROTOCOL_V1,
    ACP_PROTOCOL_V2,
    extract_mcp_capabilities,
    extract_prompt_capabilities,
    negotiate_initialize,
    supports_session_close,
    supports_session_load,
    supports_session_resume,
)
from src.harness.acp_tool_cancellation import (
    AcpToolCancelHandle,
    AcpToolCancelNotActiveError,
    AcpToolCancelUnsupportedError,
    AcpToolCancellationRegistry,
)
from src.harness.acp_turn import run_acp_turn
from src.harness.events import HarnessEvents
from src.mcp.harness_bridge import build_acp_mcp_servers


def test_negotiate_initialize_prefers_v2_in_single_roundtrip():
    seen: list[dict] = []

    def send(params: dict) -> dict:
        seen.append(params)
        return {
            "protocolVersion": 2,
            "info": {"name": "demo-v2", "version": "2.0.0"},
            "capabilities": {
                "session": {
                    "prompt": {"image": {}, "embeddedContext": {}},
                    "mcp": {"stdio": {}, "http": {}},
                },
            },
            "_meta": {"steering": {"supported": True}},
        }

    result = negotiate_initialize(
        send,
        client_capabilities={"fs": {"readTextFile": True}, "terminal": True, "elicitation": {"form": {}}},
    )
    assert len(seen) == 1
    assert seen[0]["protocolVersion"] == 2
    assert seen[0]["info"] == {"name": "AgentPark", "version": "1"}
    assert seen[0]["capabilities"] == {"elicitation": {"form": {}}}
    assert result.protocol_version == ACP_PROTOCOL_V2
    assert result.prompt_capabilities == {"image": True, "audio": False, "embeddedContext": True}
    assert result.mcp_capabilities == {"stdio": True, "http": True, "sse": False}
    assert result.steering_supported is True
    assert supports_session_resume(result.protocol_version, result.capabilities) is True
    assert supports_session_close(result.protocol_version, result.capabilities) is True
    assert supports_session_load(result.protocol_version, result.capabilities) is False


def test_negotiate_initialize_preserves_v1_caps_on_silent_downgrade():
    seen: list[dict] = []

    def send(params: dict) -> dict:
        seen.append(params)
        return {
            "protocolVersion": 1,
            "agentCapabilities": {
                "loadSession": True,
                "promptCapabilities": {"image": True, "audio": False, "embeddedContext": True},
                "mcpCapabilities": {"http": True, "sse": True},
                "sessionCapabilities": {"resume": {}, "close": {}},
            },
        }

    v1_caps = {"fs": {"readTextFile": True, "writeTextFile": True}, "terminal": True}
    result = negotiate_initialize(send, client_capabilities=v1_caps)
    assert len(seen) == 1
    assert seen[0]["clientCapabilities"] == v1_caps
    assert result.protocol_version == ACP_PROTOCOL_V1
    assert result.prompt_capabilities == {"image": True, "audio": False, "embeddedContext": True}
    assert result.mcp_capabilities == {"stdio": True, "http": True, "sse": True}
    assert supports_session_load(result.protocol_version, result.capabilities) is True


def test_negotiate_initialize_retries_pure_v2_when_strict_v2_rejects_extra_keys():
    seen: list[dict] = []

    def send(params: dict) -> dict:
        seen.append(params)
        if "clientCapabilities" in params:
            raise AcpRemoteError("initialize", {"code": -32602, "message": "Unknown key clientCapabilities"})
        return {
            "protocolVersion": 2,
            "info": {"name": "strict-v2", "version": "1.0"},
            "capabilities": {"session": {"prompt": {"image": {}}}},
        }

    result = negotiate_initialize(send, client_capabilities={"terminal": True})
    assert len(seen) == 2
    assert "clientCapabilities" not in seen[1]
    assert seen[1]["protocolVersion"] == 2
    assert result.protocol_version == ACP_PROTOCOL_V2


def test_negotiate_initialize_falls_back_to_pure_v1_on_32022():
    seen: list[dict] = []

    def send(params: dict) -> dict:
        seen.append(params)
        if params.get("protocolVersion", 1) >= 2:
            raise AcpRemoteError("initialize", {"code": -32022, "message": "Unsupported protocol version"})
        return {
            "protocolVersion": 1,
            "agentCapabilities": {"sessionCapabilities": {"resume": {}}},
        }

    result = negotiate_initialize(send, client_capabilities={"terminal": True})
    assert len(seen) == 2
    assert seen[0]["protocolVersion"] == 2
    assert seen[1]["protocolVersion"] == 1
    assert "info" not in seen[1]
    assert seen[1]["clientCapabilities"] == {"terminal": True}
    assert result.protocol_version == ACP_PROTOCOL_V1


def test_v2_config_options_and_set_config_option_wire_shape():
    response = {
        "configOptions": [
            {
                "configId": "model",
                "name": "Model",
                "category": "model",
                "type": "select",
                "currentValue": "fast",
                "options": [
                    {
                        "groupId": "g1",
                        "name": "Primary",
                        "options": [
                            {"value": "fast", "name": "Fast"},
                            {"value": "deep", "name": "Deep"},
                        ],
                    }
                ],
            },
            {
                "configId": "auto_fix",
                "name": "Auto Fix",
                "type": "boolean",
                "currentValue": False,
            },
        ]
    }
    parsed = controls(response)
    assert set(parsed) == {"model", "auto_fix"}
    assert parsed["model"]["options"] == [
        {"value": "fast", "label": "Primary / Fast"},
        {"value": "deep", "label": "Primary / Deep"},
    ]

    sent_calls: list[tuple[str, dict]] = []

    class FakeClient:
        protocol_version = 2

        def request(self, method: str, params: dict) -> dict:
            sent_calls.append((method, params))
            return {"configOptions": []}

    apply_control_value(FakeClient(), "s1", parsed, "model", "deep")
    apply_control_value(FakeClient(), "s1", parsed, "auto_fix", True)
    assert sent_calls[0] == (
        "session/set_config_option",
        {"sessionId": "s1", "configId": "model", "type": "id", "value": "deep"},
    )
    assert sent_calls[1] == (
        "session/set_config_option",
        {"sessionId": "s1", "configId": "auto_fix", "type": "boolean", "value": True},
    )


def test_build_acp_mcp_servers_adds_stdio_type_only_for_v2():
    req = SimpleNamespace(
        graph_id="g1",
        node_instance_id="n1",
        session_id="default",
        active_group_dispatch_id="",
        connect_agentpark_mcp=True,
        mcp_servers=("agentpark",),
        remote_enabled=False,
        cwd=".",
    )
    v1_servers = build_acp_mcp_servers(req, protocol_version=1)
    v2_servers = build_acp_mcp_servers(req, protocol_version=2)
    assert len(v1_servers) == 1 and "type" not in v1_servers[0]
    assert len(v2_servers) == 1 and v2_servers[0]["type"] == "stdio"


def test_v2_events_upsert_capabilities_plan_and_unknown_updates():
    emitted: list[dict] = []
    harness_events = HarnessEvents("acp_agent", "acp_agent:native", emitted.append)
    parser = AcpEvents(harness_events, protocol_version=2)
    parser.bind("sess-v2")

    # Upsert tool_call_update without prior tool_call
    parser.handle({
        "sessionId": "sess-v2",
        "update": {
            "sessionUpdate": "tool_call_update",
            "toolCallId": "tc-1",
            "name": "run_command",
            "status": "in_progress",
            "rawInput": {"cmd": "sleep 60"},
            "capabilities": {"cancel": {}},
        },
    })
    assert parser.is_tool_active("tc-1") is True
    assert parser.is_tool_cancellable("tc-1") is True

    # Omitting capabilities keeps cancel capability intact.
    parser.handle({
        "sessionId": "sess-v2",
        "update": {
            "sessionUpdate": "tool_call_update",
            "toolCallId": "tc-1",
            "title": "Running command",
        },
    })
    assert parser.is_tool_cancellable("tc-1") is True

    # Terminal status "cancelled" clears cancel capability and projects cancelled status.
    parser.handle({
        "sessionId": "sess-v2",
        "update": {
            "sessionUpdate": "tool_call_update",
            "toolCallId": "tc-1",
            "status": "cancelled",
        },
    })
    assert parser.is_tool_active("tc-1") is False
    assert parser.is_tool_cancellable("tc-1") is False
    end_events = [e for e in emitted if e.get("type") == "tool_call_end"]
    assert len(end_events) == 1
    assert end_events[0]["status"] == "cancelled"

    # v2 plan_update & plan_removed + unknown extension updates should not fail.
    parser.handle({
        "sessionId": "sess-v2",
        "update": {
            "sessionUpdate": "plan_update",
            "plan": {
                "type": "items",
                "planId": "p1",
                "entries": [{"content": "Step 1", "priority": "high", "status": "in_progress"}],
            },
        },
    })
    assert parser.plan_entries == [{"content": "Step 1", "status": "in_progress", "priority": "high"}]
    parser.handle({"sessionId": "sess-v2", "update": {"sessionUpdate": "plan_removed", "planId": "p1"}})
    assert parser.plan_entries == []
    parser.handle({"sessionId": "sess-v2", "update": {"sessionUpdate": "_vendor/custom_event", "foo": 1}})
    parser.handle({"sessionId": "sess-v2", "update": {"sessionUpdate": "subagent_update", "sessionId": "child-1"}})

    # agent_message_chunk followed by agent_message with same messageId must not duplicate text.
    parser.handle({
        "sessionId": "sess-v2",
        "update": {"sessionUpdate": "agent_message_chunk", "messageId": "m1", "content": {"type": "text", "text": "hello"}},
    })
    parser.handle({
        "sessionId": "sess-v2",
        "update": {"sessionUpdate": "agent_message", "messageId": "m1", "content": [{"type": "text", "text": "hello"}]},
    })
    assert parser.reply_text == "hello"


def test_v2_permission_outcome_handles_tool_call_and_command_subjects():
    seen_calls: list[dict] = []

    def decide(call, offered):
        seen_calls.append(call)
        return "allow_once"

    out1 = permission_outcome(
        {
            "sessionId": "s1",
            "title": "Run tool",
            "subject": {"type": "tool_call", "toolCall": {"toolCallId": "tc-1", "name": "bash"}},
            "options": [{"optionId": "allow", "name": "Allow", "kind": "allow_once"}],
        },
        decide,
        protocol_version=2,
    )
    assert out1 == {"outcome": "selected", "optionId": "allow"}
    assert seen_calls[-1]["toolCallId"] == "tc-1"

    out2 = permission_outcome(
        {
            "sessionId": "s1",
            "title": "Run shell",
            "subject": {"type": "command", "command": "pytest", "cwd": "/repo", "toolCallId": "tc-2"},
            "options": [{"optionId": "allow", "name": "Allow", "kind": "allow_once"}],
        },
        decide,
        protocol_version=2,
    )
    assert out2 == {"outcome": "selected", "optionId": "allow"}
    assert seen_calls[-1]["command"] == "pytest"


def test_v2_end_to_end_turn_and_tool_call_cancel(tmp_path):
    """Real AcpClient <-> fake ACP v2 stdio server executing `tool_call/cancel` mid-turn."""
    server_script = tmp_path / "fake_acp_v2_server.py"
    server_script.write_text(
        """
import json, sys

def send(obj):
    sys.stdout.write(json.dumps(obj) + "\\n")
    sys.stdout.flush()

for line in sys.stdin:
    msg = json.loads(line)
    mid = msg.get("id")
    method = msg.get("method")
    params = msg.get("params") or {}
    if method == "initialize":
        send({
            "jsonrpc": "2.0",
            "id": mid,
            "result": {
                "protocolVersion": 2,
                "info": {"name": "fake-v2", "version": "1.0"},
                "capabilities": {"session": {"prompt": {"image": {}}, "mcp": {"stdio": {}}}},
            },
        })
    elif method == "session/new":
        send({"jsonrpc": "2.0", "id": mid, "result": {"sessionId": "v2-sess-1", "configOptions": []}})
    elif method == "session/prompt":
        sid = params["sessionId"]
        send({"jsonrpc": "2.0", "id": mid, "result": {"messageId": "user-m1"}})
        send({"jsonrpc": "2.0", "method": "session/update", "params": {
            "sessionId": sid, "update": {"sessionUpdate": "state_update", "state": "running"}
        }})
        send({"jsonrpc": "2.0", "method": "session/update", "params": {
            "sessionId": sid, "update": {
                "sessionUpdate": "tool_call_update",
                "toolCallId": "tc-cancel-me",
                "name": "long_cmd",
                "status": "in_progress",
                "rawInput": {"cmd": "sleep 999"},
                "capabilities": {"cancel": {}},
            }
        }})
    elif method == "tool_call/cancel":
        sid = params["sessionId"]
        tcid = params["toolCallId"]
        send({"jsonrpc": "2.0", "id": mid, "result": {}})
        send({"jsonrpc": "2.0", "method": "session/update", "params": {
            "sessionId": sid, "update": {
                "sessionUpdate": "tool_call_update",
                "toolCallId": tcid,
                "status": "cancelled",
                "rawOutput": "Stopped by user",
            }
        }})
        send({"jsonrpc": "2.0", "method": "session/update", "params": {
            "sessionId": sid, "update": {
                "sessionUpdate": "agent_message_chunk",
                "messageId": "asst-m1",
                "content": {"type": "text", "text": "Tool was cancelled."},
            }
        }})
        send({"jsonrpc": "2.0", "method": "session/update", "params": {
            "sessionId": sid, "update": {
                "sessionUpdate": "state_update",
                "state": "idle",
                "stopReason": "end_turn",
            }
        }})
""".strip(),
        encoding="utf-8",
    )

    emitted: list[dict] = []
    tool_started = threading.Event()

    def on_event(ev: dict) -> None:
        emitted.append(ev)
        if ev.get("type") == "tool_call_start" and ev.get("call_id") == "tc-cancel-me":
            tool_started.set()

    config_path = str(tmp_path / "node" / "config.json")
    client = AcpClient([sys.executable, "-u", str(server_script)], cwd=str(tmp_path), on_update=lambda _p: None)
    try:
        init_info = initialize(client)
        assert init_info["protocolVersion"] == 2
        assert client.protocol_version == 2
        created = client.request("session/new", {"cwd": str(tmp_path), "mcpServers": []})
        sid = created["sessionId"]

        req = SimpleNamespace(instruction="", input_envelope=None, config_path=config_path)
        events = HarnessEvents("acp_agent", "acp_agent:native", on_event)
        turn_result: list[object] = []
        turn_error: list[BaseException] = []

        def run_worker():
            try:
                turn_result.append(
                    run_acp_turn(
                        client,
                        sid,
                        "run long command",
                        req,
                        events,
                        protocol_version=2,
                        config_path=config_path,
                    )
                )
            except BaseException as exc:
                turn_error.append(exc)

        worker = threading.Thread(target=run_worker, daemon=True)
        worker.start()
        assert tool_started.wait(timeout=5.0), "Tool never started"

        cancel_resp = AcpToolCancellationRegistry.instance().request_cancel(config_path, "tc-cancel-me")
        assert cancel_resp["call_id"] == "tc-cancel-me"
        assert cancel_resp["protocol_version"] == 2

        worker.join(timeout=5.0)
        assert not worker.is_alive(), "ACP v2 turn did not finish after tool_call/cancel"
        assert not turn_error, f"Turn failed: {turn_error[0]}"
        assert turn_result and turn_result[0].text == "Tool was cancelled."
        ends = [e for e in emitted if e.get("type") == "tool_call_end"]
        assert len(ends) == 1 and ends[0]["status"] == "cancelled"
    finally:
        client.close()


def test_backend_stop_tool_call_explicit_errors_for_acp_v1_v2_and_other_nodes(monkeypatch, tmp_path):
    from src.web_backend.core import BackendCore
    from src.node_storage import runtime_paths

    monkeypatch.setattr(runtime_paths, "_get_runtime_root", lambda: str(tmp_path))
    monkeypatch.setattr(runtime_paths, "_get_graphs_dir", lambda: str(tmp_path / "memories"))

    core = BackendCore()
    graph_id = "g_stop"
    (tmp_path / "memories" / graph_id).mkdir(parents=True, exist_ok=True)
    (tmp_path / "memories" / graph_id / "config.json").write_text(
        json.dumps({"id": graph_id, "name": "Test"}),
        encoding="utf-8",
    )

    def make_node(node_id: str, type_id: str) -> Path:
        nd = tmp_path / "memories" / graph_id / node_id
        nd.mkdir(parents=True, exist_ok=True)
        cfg = nd / "config.json"
        cfg.write_text(json.dumps({"node_id": node_id, "type_id": type_id, "state": "working"}), encoding="utf-8")
        return cfg

    # 1. ACP node running ACP v1 -> explicit 400 mentioning ACP v1 / ACP v2
    acp_v1_cfg = make_node("acp-v1", "acp_agent_node")
    v1_handle = AcpToolCancelHandle.create(
        protocol_version=1,
        session_id="s-v1",
        is_tool_active=lambda cid: cid == "c1",
        is_tool_cancellable=lambda _cid: False,
    )
    reg = AcpToolCancellationRegistry.instance()
    reg.register(str(acp_v1_cfg), v1_handle)
    try:
        with pytest.raises(HTTPException) as exc_info:
            core.node_ops.control_node_instance("acp-v1", {"action": "stop_tool_call", "call_id": "c1"}, graph_id)
        assert exc_info.value.status_code == 400
        assert "ACP v1" in exc_info.value.detail
        assert "tool_call/cancel" in exc_info.value.detail
    finally:
        reg.unregister(str(acp_v1_cfg), v1_handle)

    # 2. ACP node running ACP v2 where tool does NOT advertise capabilities.cancel -> explicit 400
    acp_v2_cfg = make_node("acp-v2", "acp_agent_node")
    v2_no_cap = AcpToolCancelHandle.create(
        protocol_version=2,
        session_id="s-v2",
        is_tool_active=lambda cid: cid == "c2",
        is_tool_cancellable=lambda _cid: False,
    )
    reg.register(str(acp_v2_cfg), v2_no_cap)
    try:
        with pytest.raises(HTTPException) as exc_info:
            core.node_ops.control_node_instance("acp-v2", {"action": "stop_tool_call", "call_id": "c2"}, graph_id)
        assert exc_info.value.status_code == 400
        assert "capabilities.cancel" in exc_info.value.detail
    finally:
        reg.unregister(str(acp_v2_cfg), v2_no_cap)

    # 3. ACP node running ACP v2 with cancellable tool -> 200 OK & queued
    v2_cap = AcpToolCancelHandle.create(
        protocol_version=2,
        session_id="s-v2",
        is_tool_active=lambda cid: cid == "c3",
        is_tool_cancellable=lambda cid: cid == "c3",
    )
    reg.register(str(acp_v2_cfg), v2_cap)
    try:
        resp = core.node_ops.control_node_instance("acp-v2", {"action": "stop_tool_call", "call_id": "c3"}, graph_id)
        assert resp["ok"] is True
        assert resp["call_id"] == "c3"
        from src.harness.acp_tool_cancellation import AcpToolCancelRequest
        assert v2_cap.drain_pending() == [AcpToolCancelRequest(call_id="c3", reason="")]

        # 3b. With reason -> reason is preserved in queued request
        v2_cap_reason = AcpToolCancelHandle.create(
            protocol_version=2,
            session_id="s-v2",
            is_tool_active=lambda cid: cid == "c4",
            is_tool_cancellable=lambda cid: cid == "c4",
        )
        reg.register(str(acp_v2_cfg), v2_cap_reason)
        try:
            resp2 = core.node_ops.control_node_instance(
                "acp-v2",
                {"action": "stop_tool_call", "call_id": "c4", "reason": "改用增量编译"},
                graph_id,
            )
            assert resp2["ok"] is True
            assert v2_cap_reason.drain_pending() == [AcpToolCancelRequest(call_id="c4", reason="改用增量编译")]
        finally:
            reg.unregister(str(acp_v2_cfg), v2_cap_reason)
    finally:
        reg.unregister(str(acp_v2_cfg), v2_cap)

    # 4. ACP node with inactive tool -> 409
    with pytest.raises(HTTPException) as exc_info:
        core.node_ops.control_node_instance("acp-v2", {"action": "stop_tool_call", "call_id": "missing"}, graph_id)
    assert exc_info.value.status_code == 409

    # 5. Non-ACP / non-agent node -> explicit 400 (no longer generic "node control is not supported")
    make_node("codex-1", "codex_node")
    with pytest.raises(HTTPException) as exc_info:
        core.node_ops.control_node_instance("codex-1", {"action": "stop_tool_call", "call_id": "c9"}, graph_id)
    assert exc_info.value.status_code == 400
    assert "codex_node" in exc_info.value.detail
    assert "tool_call/cancel" in exc_info.value.detail


def test_v2_tool_call_cancel_with_reason_strategy_a_cancels_and_reprompts(tmp_path):
    """Strategy A: ACP v2 server without steering receives tool_call/cancel + session/cancel + reprompt with reason."""
    server_script = tmp_path / "fake_acp_v2_strategy_a.py"
    server_script.write_text(
        """
import json, sys

def send(obj):
    sys.stdout.write(json.dumps(obj) + "\\n")
    sys.stdout.flush()

prompt_count = 0
seen_tool_cancel = None

for line in sys.stdin:
    msg = json.loads(line)
    mid = msg.get("id")
    method = msg.get("method")
    params = msg.get("params") or {}
    if method == "initialize":
        send({
            "jsonrpc": "2.0",
            "id": mid,
            "result": {
                "protocolVersion": 2,
                "info": {"name": "fake-v2-ext", "version": "1.0"},
                "capabilities": {"session": {"prompt": {}, "mcp": {"stdio": {}}}},
            },
        })
    elif method == "session/new":
        send({"jsonrpc": "2.0", "id": mid, "result": {"sessionId": "v2-strat-a", "configOptions": []}})
    elif method == "session/prompt":
        prompt_count += 1
        sid = params["sessionId"]
        send({"jsonrpc": "2.0", "id": mid, "result": {"messageId": f"u-{prompt_count}"}})
        send({"jsonrpc": "2.0", "method": "session/update", "params": {
            "sessionId": sid, "update": {"sessionUpdate": "state_update", "state": "running"}
        }})
        if prompt_count == 1:
            send({"jsonrpc": "2.0", "method": "session/update", "params": {
                "sessionId": sid, "update": {
                    "sessionUpdate": "tool_call_update",
                    "toolCallId": "tc-cmd-1",
                    "name": "run_command",
                    "status": "in_progress",
                    "rawInput": {"CommandLine": "sleep 999"},
                    "capabilities": {"cancel": {}},
                }
            }})
        else:
            prompt_text = params["prompt"][0]["text"]
            assert seen_tool_cancel == {"sessionId": sid, "toolCallId": "tc-cmd-1"}, seen_tool_cancel
            send({"jsonrpc": "2.0", "method": "session/update", "params": {
                "sessionId": sid, "update": {
                    "sessionUpdate": "agent_message_chunk",
                    "messageId": "asst-2",
                    "content": {"type": "text", "text": f"ACK:{prompt_text}"},
                }
            }})
            send({"jsonrpc": "2.0", "method": "session/update", "params": {
                "sessionId": sid, "update": {
                    "sessionUpdate": "state_update",
                    "state": "idle",
                    "stopReason": "end_turn",
                }
            }})
    elif method == "tool_call/cancel":
        seen_tool_cancel = dict(params)
        send({"jsonrpc": "2.0", "id": mid, "result": {}})
        send({"jsonrpc": "2.0", "method": "session/update", "params": {
            "sessionId": params["sessionId"], "update": {
                "sessionUpdate": "tool_call_update",
                "toolCallId": params["toolCallId"],
                "status": "cancelled",
                "rawOutput": "Cancelled",
            }
        }})
    elif method == "session/cancel":
        send({"jsonrpc": "2.0", "method": "session/update", "params": {
            "sessionId": params["sessionId"], "update": {
                "sessionUpdate": "state_update",
                "state": "idle",
                "stopReason": "cancelled",
            }
        }})
""".strip(),
        encoding="utf-8",
    )

    tool_started = threading.Event()

    def on_event(ev: dict) -> None:
        if ev.get("type") == "tool_call_start" and ev.get("call_id") == "tc-cmd-1":
            tool_started.set()

    config_path = str(tmp_path / "node" / "config.json")
    client = AcpClient([sys.executable, "-u", str(server_script)], cwd=str(tmp_path), on_update=lambda _p: None)
    try:
        init_info = initialize(client)
        assert init_info["protocolVersion"] == 2
        assert client.tool_call_cancel_supported is True
        assert client.tool_call_cancel_reason_supported is False
        sid = client.request("session/new", {"cwd": str(tmp_path), "mcpServers": []})["sessionId"]

        req = SimpleNamespace(instruction="", input_envelope=None, config_path=config_path)
        events = HarnessEvents("acp_agent", "acp_agent:native", on_event)
        turn_result: list[object] = []
        turn_error: list[BaseException] = []

        def run_worker():
            try:
                turn_result.append(
                    run_acp_turn(
                        client,
                        sid,
                        "build everything",
                        req,
                        events,
                        protocol_version=2,
                        config_path=config_path,
                    )
                )
            except BaseException as exc:
                turn_error.append(exc)

        worker = threading.Thread(target=run_worker, daemon=True)
        worker.start()
        assert tool_started.wait(5), "ACP v2 tool_call_start was not observed"

        info = AcpToolCancellationRegistry.instance().request_cancel(
            config_path,
            "tc-cmd-1",
            reason="不要关闭编辑器，只编译 TS",
        )
        assert info["reason"] == "不要关闭编辑器，只编译 TS"

        worker.join(8)
        assert not worker.is_alive(), "Strategy A ACP v2 turn did not finish"
        assert not turn_error, f"Unexpected turn error: {turn_error!r}"
        assert len(turn_result) == 1
        assert "run_command" in turn_result[0].text
        assert "tc-cmd-1" in turn_result[0].text
        assert "不要关闭编辑器，只编译 TS" in turn_result[0].text
    finally:
        client.close()


def test_v2_tool_call_cancel_with_reason_uses_steering_when_supported(tmp_path):
    """ACP v2 server advertising _session/steering receives tool_call/cancel + _session/steering without session/cancel."""
    server_script = tmp_path / "fake_acp_v2_steer_reason.py"
    server_script.write_text(
        """
import json, sys

def send(obj):
    sys.stdout.write(json.dumps(obj) + "\\n")
    sys.stdout.flush()

cancelled_tool = False

for line in sys.stdin:
    msg = json.loads(line)
    mid = msg.get("id")
    method = msg.get("method")
    params = msg.get("params") or {}
    if method == "initialize":
        send({
            "jsonrpc": "2.0",
            "id": mid,
            "result": {
                "protocolVersion": 2,
                "info": {"name": "fake-v2-steer", "version": "1.0"},
                "capabilities": {"session": {"prompt": {}, "mcp": {"stdio": {}}}},
                "_meta": {"steering": {"supported": True}},
            },
        })
    elif method == "session/new":
        send({"jsonrpc": "2.0", "id": mid, "result": {"sessionId": "v2-steer", "configOptions": []}})
    elif method == "session/prompt":
        sid = params["sessionId"]
        send({"jsonrpc": "2.0", "id": mid, "result": {"messageId": "u-1"}})
        send({"jsonrpc": "2.0", "method": "session/update", "params": {
            "sessionId": sid, "update": {"sessionUpdate": "state_update", "state": "running"}
        }})
        send({"jsonrpc": "2.0", "method": "session/update", "params": {
            "sessionId": sid, "update": {
                "sessionUpdate": "tool_call_update",
                "toolCallId": "tc-steer-1",
                "name": "run_command",
                "status": "in_progress",
                "capabilities": {"cancel": {}},
            }
        }})
    elif method == "tool_call/cancel":
        cancelled_tool = True
        send({"jsonrpc": "2.0", "id": mid, "result": {}})
        send({"jsonrpc": "2.0", "method": "session/update", "params": {
            "sessionId": params["sessionId"], "update": {
                "sessionUpdate": "tool_call_update",
                "toolCallId": params["toolCallId"],
                "status": "cancelled",
            }
        }})
    elif method == "_session/steering":
        sid = params["sessionId"]
        steer_text = params["prompt"][0]["text"]
        assert cancelled_tool is True
        send({"jsonrpc": "2.0", "id": mid, "result": {"outcome": "injected"}})
        send({"jsonrpc": "2.0", "method": "session/update", "params": {
            "sessionId": sid, "update": {
                "sessionUpdate": "agent_message_chunk",
                "messageId": "asst-s1",
                "content": {"type": "text", "text": f"STEERED:{steer_text}"},
            }
        }})
        send({"jsonrpc": "2.0", "method": "session/update", "params": {
            "sessionId": sid, "update": {
                "sessionUpdate": "state_update",
                "state": "idle",
                "stopReason": "end_turn",
            }
        }})
    elif method == "session/cancel":
        raise AssertionError("session/cancel must not be sent when steering is supported")
""".strip(),
        encoding="utf-8",
    )

    tool_started = threading.Event()

    def on_event(ev: dict) -> None:
        if ev.get("type") == "tool_call_start" and ev.get("call_id") == "tc-steer-1":
            tool_started.set()

    config_path = str(tmp_path / "node_steer" / "config.json")
    client = AcpClient([sys.executable, "-u", str(server_script)], cwd=str(tmp_path), on_update=lambda _p: None)
    try:
        initialize(client)
        sid = client.request("session/new", {"cwd": str(tmp_path), "mcpServers": []})["sessionId"]
        req = SimpleNamespace(instruction="", input_envelope=None, config_path=config_path)
        events = HarnessEvents("acp_agent", "acp_agent:native", on_event)
        turn_result: list[object] = []
        turn_error: list[BaseException] = []

        def run_worker():
            try:
                turn_result.append(
                    run_acp_turn(
                        client,
                        sid,
                        "build",
                        req,
                        events,
                        steering_supported=True,
                        protocol_version=2,
                        config_path=config_path,
                    )
                )
            except BaseException as exc:
                turn_error.append(exc)

        worker = threading.Thread(target=run_worker, daemon=True)
        worker.start()
        assert tool_started.wait(5)

        AcpToolCancellationRegistry.instance().request_cancel(
            config_path,
            "tc-steer-1",
            reason="先跑单元测试",
        )
        worker.join(8)
        assert not worker.is_alive()
        assert not turn_error
        assert "STEERED:" in turn_result[0].text
        assert "先跑单元测试" in turn_result[0].text
    finally:
        client.close()
