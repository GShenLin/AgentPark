"""Tests for AgentPark ACP Server native tool_call/cancel with _meta.reason."""
from __future__ import annotations

import io
import json
import os
from pathlib import Path
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from src.acp_agent import execution
from src.acp_agent.events import TurnEvents
from src.acp_agent.rpc import RpcError
from src.acp_agent.server import AgentServer
from src.harness.acp_client import AcpClient
from src.harness.acp_controls import initialize
from src.harness.acp_tool_cancellation import AcpToolCancellationRegistry
from src.harness.acp_turn import run_acp_turn
from src.harness.events import HarnessEvents
from src.runtime_cancellation import CancellationRequested, sleep_with_cancel
from src.tool.base_tool import BaseTool
from src.tool.tool_call_protocol import ToolCallEnvelope


def _frames(output: io.BytesIO) -> list[dict]:
    return [json.loads(line) for line in output.getvalue().splitlines()]


def test_agentpark_acp_server_advertises_tool_call_cancel_and_reason_capability():
    output = io.BytesIO()
    server = AgentServer(output, graph_id="default")
    init = server.dispatch(1, "initialize", {"protocolVersion": 1})
    assert init["protocolVersion"] == 1
    assert init["_meta"]["toolCallCancel"] == {"supported": True, "reason": True}


def test_agentpark_acp_turn_events_advertises_cancel_capability_on_tool_start():
    emitted: list[dict] = []
    events = TurnEvents(emitted.append, lambda _ev: None)
    events.handle({"type": "tool_call_start", "call_id": "call-42", "name": "workspace_exec", "arguments": {"cmd": "ls"}})
    assert emitted[0]["sessionUpdate"] == "tool_call"
    assert emitted[0]["toolCallId"] == "call-42"
    assert emitted[0]["capabilities"] == {"cancel": {}}


def test_agentpark_acp_server_tool_call_cancel_with_reason_reaches_base_tool(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTPARK_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.delenv("AGENTPARK_CONFIG_PATH", raising=False)
    config = tmp_path / "config"
    config.mkdir()
    (config / "modelProvider.json").write_text(json.dumps({"providers": {
        "p": {"type": "openai", "model": "tiny", "supportmode": ["chat"]},
    }}), encoding="utf-8")
    (config / "agent-creation-defaults.local.json").write_text('{"provider_id":"p"}', encoding="utf-8")

    output = io.BytesIO()
    server = AgentServer(output, graph_id="default")
    server.dispatch(0, "initialize", {"protocolVersion": 1})
    sid = server.dispatch(1, "session/new", {"cwd": str(tmp_path), "mcpServers": []})["sessionId"]

    tool_started = threading.Event()
    observed_execution: list[object] = []

    def fake_run_turn(*, begin_tool_call_cancellation, end_tool_call_cancellation, cancelled, emit, **kwargs):
        agent = SimpleNamespace(
            cancel_event=cancelled,
            tool_event_callback=lambda ev: None,
            _agentpark_begin_tool_call_cancellation=begin_tool_call_cancellation,
            _agentpark_end_tool_call_cancellation=end_tool_call_cancellation,
        )
        tool = BaseTool(agent)

        from src.runtime_cancellation import current_tool_call_cancel_source

        def cancellable_tool():
            tool_started.set()
            sleep_with_cancel(5.0, current_tool_call_cancel_source())
            return "finished"

        cancellable_tool.tool_cooperative_cancellation = True
        tool.function_map["slow_op"] = cancellable_tool
        exec_res = tool.execute_tool_call(
            ToolCallEnvelope(call_id="call-99", name="slow_op", arguments={}, arguments_json="{}", provider="openai")
        )
        observed_execution.append(exec_res)
        return {"stopReason": "end_turn"}

    monkeypatch.setattr(execution, "run_turn", fake_run_turn)
    server.dispatch("turn-1", "session/prompt", {"sessionId": sid, "prompt": [{"type": "text", "text": "go"}]})
    worker = server.running[sid].thread
    try:
        assert tool_started.wait(5), "Tool did not start"
        # Unknown toolCallId -> -32602
        with pytest.raises(RpcError) as exc_info:
            server.dispatch(2, "tool_call/cancel", {"sessionId": sid, "toolCallId": "missing"})
        assert exc_info.value.payload["code"] == -32602

        # Active toolCallId with _meta.reason -> {}
        res = server.dispatch(
            3,
            "tool_call/cancel",
            {"sessionId": sid, "toolCallId": "call-99", "_meta": {"reason": "不用全量编译"}},
        )
        assert res == {}

        worker.join(5)
        assert not worker.is_alive()
        assert len(observed_execution) == 1
        ex = observed_execution[0]
        assert ex.status == "stopped"
        payload = json.loads(ex.cleaned_result)
        assert payload["result"] == "UserStoppedThisCall"
        assert payload["user_reason"] == "不用全量编译"
        replies = [msg for msg in _frames(output) if msg.get("id") == "turn-1"]
        assert replies and replies[0]["result"] == {"stopReason": "end_turn"}
    finally:
        server.serve(io.BytesIO())


def test_acp_client_sends_meta_reason_natively_when_server_advertises_tool_call_cancel_reason(tmp_path):
    """When server advertises _meta.toolCallCancel={supported:True, reason:True} (even on v1),
    client sends tool_call/cancel with _meta.reason and does NOT send session/cancel or steering."""
    server_script = tmp_path / "fake_agentpark_acp_server.py"
    server_script.write_text(
        """
import json, sys

def send(obj):
    sys.stdout.write(json.dumps(obj) + "\\n")
    sys.stdout.flush()

prompt_id = None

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
                "protocolVersion": 1,
                "agentInfo": {"name": "agentpark", "version": "0.1.0"},
                "agentCapabilities": {"loadSession": True},
                "_meta": {
                    "steering": {"supported": True},
                    "toolCallCancel": {"supported": True, "reason": True},
                },
            },
        })
    elif method == "session/new":
        send({"jsonrpc": "2.0", "id": mid, "result": {"sessionId": "ap-1", "configOptions": []}})
    elif method == "session/prompt":
        prompt_id = mid
        sid = params["sessionId"]
        send({"jsonrpc": "2.0", "method": "session/update", "params": {
            "sessionId": sid, "update": {
                "sessionUpdate": "tool_call",
                "toolCallId": "ap-tc-1",
                "name": "workspace_exec",
                "title": "workspace_exec",
                "status": "in_progress",
                "capabilities": {"cancel": {}},
            }
        }})
    elif method == "tool_call/cancel":
        reason = (params.get("_meta") or {}).get("reason")
        send({"jsonrpc": "2.0", "id": mid, "result": {}})
        send({"jsonrpc": "2.0", "method": "session/update", "params": {
            "sessionId": params["sessionId"], "update": {
                "sessionUpdate": "tool_call_update",
                "toolCallId": params["toolCallId"],
                "status": "failed",
                "rawOutput": {"result": "UserStoppedThisCall", "user_reason": reason},
            }
        }})
        send({"jsonrpc": "2.0", "method": "session/update", "params": {
            "sessionId": params["sessionId"], "update": {
                "sessionUpdate": "agent_message_chunk",
                "messageId": "m-1",
                "content": {"type": "text", "text": f"NATIVE_REASON:{reason}"},
            }
        }})
        send({"jsonrpc": "2.0", "id": prompt_id, "result": {"stopReason": "end_turn"}})
    elif method in ("session/cancel", "_session/steering"):
        raise AssertionError(f"Unexpected fallback method when native reason is supported: {method}")
""".strip(),
        encoding="utf-8",
    )

    tool_started = threading.Event()

    def on_event(ev: dict) -> None:
        if ev.get("type") == "tool_call_start" and ev.get("call_id") == "ap-tc-1":
            tool_started.set()

    config_path = str(tmp_path / "ap_node" / "config.json")
    client = AcpClient([sys.executable, "-u", str(server_script)], cwd=str(tmp_path), on_update=lambda _p: None)
    try:
        init_info = initialize(client)
        assert init_info["protocolVersion"] == 1
        assert client.tool_call_cancel_supported is True
        assert client.tool_call_cancel_reason_supported is True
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
                        "run build",
                        req,
                        events,
                        steering_supported=True,
                        protocol_version=1,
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
            "ap-tc-1",
            reason="跳过 C++ 只构建 TS",
        )
        worker.join(8)
        assert not worker.is_alive()
        assert not turn_error
        assert turn_result[0].text == "NATIVE_REASON:跳过 C++ 只构建 TS"
    finally:
        client.close()


def test_builtin_agent_tool_call_cancellation_registry_passes_reason_to_base_tool(tmp_path):
    from src.runtime_cancellation import CancellationSignal, current_tool_call_cancel_source
    from src.web_backend.tool_call_cancellation import ToolCallCancellationRegistry

    registry = ToolCallCancellationRegistry()
    config_path = str(tmp_path / "agent" / "config.json")
    started = threading.Event()
    node_cancel = CancellationSignal()

    agent = SimpleNamespace(
        cancel_event=node_cancel,
        tool_event_callback=lambda _ev: None,
        _agentpark_begin_tool_call_cancellation=lambda cid: registry.begin(config_path, cid),
        _agentpark_end_tool_call_cancellation=lambda cid, ev: registry.end(config_path, cid, ev),
    )
    tool = BaseTool(agent)

    def long_cmd():
        started.set()
        sleep_with_cancel(5.0, current_tool_call_cancel_source())
        return "done"

    long_cmd.tool_cooperative_cancellation = True
    tool.function_map["long_cmd"] = long_cmd
    results: list[object] = []

    worker = threading.Thread(
        target=lambda: results.append(
            tool.execute_tool_call(
                ToolCallEnvelope(call_id="builtin-1", name="long_cmd", arguments={}, arguments_json="{}", provider="openai")
            )
        ),
        daemon=True,
    )
    worker.start()
    assert started.wait(5)

    assert registry.request(config_path, "builtin-1", reason="不要杀掉编辑器进程") is True
    worker.join(5)
    assert not worker.is_alive()
    assert len(results) == 1
    payload = json.loads(results[0].cleaned_result)
    assert results[0].status == "stopped"
    assert payload["result"] == "UserStoppedThisCall"
    assert payload["user_reason"] == "不要杀掉编辑器进程"
    assert "不要杀掉编辑器进程" in payload["error"]
