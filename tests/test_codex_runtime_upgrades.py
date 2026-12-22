"""Tests for Codex config contracts, replay hydration, fork/isolation params, and UTF-8 pipes."""
from __future__ import annotations

import json
import sys
import pytest

from nodes.codex_node.config import load_codex_node_run_request
from nodes.codex_node.runtime.app_server_client import CodexAppServerClient, CodexAppServerError
from nodes.codex_node.runtime.live_bridge import CodexLiveBridge
from nodes.codex_node.runtime.model_catalog import CodexModelCatalogError, resolve_codex_runtime_model
from nodes.codex_node.runtime.replay_state import REPLAY_OUTPUT_TRUNCATION_CHARS, ReplayAndProgressState
from src.harness.jsonl_process import JsonlProcess


def test_codex_config_accepts_new_efforts_indexed_search_and_approval_settings(tmp_path):
    cfg = tmp_path / "config.json"
    cfg.write_text(
        json.dumps(
            {
                "provider_id": "openai",
                "model": "gpt-6.3-astra",
                "working_path": str(tmp_path),
                "sandbox": "workspace-write",
                "reasoning_effort": "persistent",
                "reasoning_summary": "concise",
                "service_tier": "priority",
                "web_search": "indexed",
                "approval_policy": "on-request",
                "approvals_reviewer": "auto_review",
            }
        ),
        encoding="utf-8",
    )

    req = load_codex_node_run_request({"graph_id": "g1", "node_id": "n1"}, config_path=str(cfg))
    assert req.reasoning_effort == "persistent"
    assert req.reasoning_summary == "concise"
    assert req.service_tier == "priority"
    assert req.web_search == "indexed"
    assert req.approval_policy == "on-request"
    assert req.approvals_reviewer == "auto_review"

    cfg.write_text(json.dumps({"provider_id": "openai", "working_path": str(tmp_path), "approval_policy": "on-failure"}), encoding="utf-8")
    with pytest.raises(ValueError, match="Unsupported Codex approval_policy"):
        load_codex_node_run_request({}, config_path=str(cfg))

    cfg.write_text(json.dumps({"provider_id": "openai", "working_path": str(tmp_path), "reasoning_effort": "bogus"}), encoding="utf-8")
    with pytest.raises(ValueError, match="supported:.*persistent"):
        load_codex_node_run_request({}, config_path=str(cfg))


def test_model_catalog_parses_astra_descriptor_and_lists_supported_efforts_on_error():
    astra = {
        "id": "gpt-6.3-astra",
        "model": "gpt-6.3-astra",
        "displayName": "GPT-6.3-Astra",
        "isDefault": True,
        "defaultReasoningEffort": "low",
        "contextWindow": 272000,
        "maxContextWindow": 872000,
        "inputModalities": ["text", "image", "audio"],
        "serviceTiers": [{"id": "priority", "name": "Fast"}],
        "supportedReasoningEfforts": [
            {"reasoningEffort": e} for e in ("low", "medium", "high", "xhigh", "max", "ultra", "persistent")
        ],
    }

    def request(method, params, **_kwargs):
        assert method == "model/list"
        return {"data": [astra], "nextCursor": None}

    sel = resolve_codex_runtime_model(request, "gpt-6.3-astra", reasoning_effort="persistent")
    assert sel.source == "requested" and sel.catalog_size == 1 and sel.descriptor is not None
    assert sel.descriptor.context_window == 272000 and sel.descriptor.max_context_window == 872000
    assert sel.descriptor.service_tiers == ("priority",)
    assert "max" in sel.descriptor.supported_reasoning_efforts
    assert "persistent" in sel.descriptor.supported_reasoning_efforts

    with pytest.raises(CodexModelCatalogError, match=r"supported: .*persistent"):
        resolve_codex_runtime_model(request, "gpt-6.3-astra", reasoning_effort="minimal")


def test_live_bridge_hydrates_replay_preserves_overlap_suffix_and_ignores_late_deltas():
    events = []
    bridge = CodexLiveBridge(events.append)

    # 1. Resume replays unfinished agentMessage, streams rest, completes, and ignores late delta on sealed itemId.
    bridge.handle({"method": "item/started", "params": {"item": {"type": "agentMessage", "id": "m1", "text": "Hello "}}})
    bridge.handle({"method": "item/started", "params": {"item": {"type": "agentMessage", "id": "m1", "text": "Hello "}}})
    bridge.handle({"method": "item/agentMessage/delta", "params": {"itemId": "m1", "delta": "world", "rendererFormat": "markdown"}})
    bridge.handle({"method": "item/completed", "params": {"item": {"type": "agentMessage", "id": "m1", "text": "Hello world"}}})
    bridge.handle({"method": "item/agentMessage/delta", "params": {"itemId": "m1", "delta": "LATE"}})

    msg_deltas = [e for e in events if e["type"] == "node_message_delta"]
    assert [e["delta"] for e in msg_deltas] == ["Hello ", "world"]
    assert bridge.text == "Hello world"

    # 2. Overlap merge on 20k-truncated command output preserves both existing prefix AND new suffix.
    full_local = "a" * 25_000
    replayed_tail = ("a" * (REPLAY_OUTPUT_TRUNCATION_CHARS - 1)) + "b"
    bridge._tool_outputs["cmd-1"] = full_local
    bridge.handle(
        {
            "method": "item/started",
            "params": {
                "item": {
                    "type": "commandExecution",
                    "id": "cmd-1",
                    "command": "pytest",
                    "cwd": ".",
                    "status": "inProgress",
                    "aggregatedOutput": replayed_tail,
                }
            },
        }
    )
    assert bridge._tool_outputs["cmd-1"] == full_local + "b"
    start_event = [e for e in events if e["type"] == "tool_call_start"][-1]
    assert start_event["output_truncated_on_replay"] is True


def test_live_bridge_coalesces_mcp_task_progress_and_seals_completed_items():
    events = []
    bridge = CodexLiveBridge(events.append)

    bridge.handle({"method": "item/mcpToolCall/progress", "params": {"threadId": "t1", "turnId": "u1", "itemId": "mcp-1", "message": "Step 1"}})
    bridge.handle({"method": "item/mcpToolCall/progress", "params": {"threadId": "t1", "turnId": "u1", "itemId": "mcp-1", "message": "Step 1"}})
    bridge.handle({"method": "item/mcpToolCall/progress", "params": {"threadId": "t1", "turnId": "u1", "itemId": "mcp-1", "message": "Step 2"}})
    completed_item = {
        "type": "mcpToolCall",
        "id": "mcp-1",
        "server": "remote",
        "tool": "build",
        "status": "completed",
        "arguments": {},
        "result": {"content": [{"type": "text", "text": "ok"}]},
    }
    bridge.handle({"method": "item/completed", "params": {"item": completed_item}})
    bridge.handle({"method": "item/completed", "params": {"item": completed_item}})
    bridge.handle({"method": "item/mcpToolCall/progress", "params": {"threadId": "t1", "turnId": "u1", "itemId": "mcp-1", "message": "Late"}})

    progress_events = [e for e in events if e["type"] == "tool_call_progress"]
    assert [e["message"] for e in progress_events] == ["Step 1", "Step 2"]
    assert len([e for e in events if e["type"] == "tool_call_end"]) == 1

    state = ReplayAndProgressState()
    assert state.record_mcp_progress({"itemId": "mcp-2", "message": "10%"}, coalesce=True) is None
    assert state.record_mcp_progress({"itemId": "mcp-2", "message": "90%"}, coalesce=True) is None
    assert state.flush_mcp_progress() == [{"call_id": "mcp-2", "message": "90%"}]


def test_start_thread_with_result_enforces_isolation_and_preserves_fork_options():
    client = object.__new__(CodexAppServerClient)
    sent = []

    def fake_request(method, params, **_kwargs):
        sent.append((method, params))
        if method == "thread/start":
            return {
                "thread": {"id": "thr-1", "turns": []},
                "model": params["model"],
                "modelProvider": params["modelProvider"],
                "reasoningEffort": None,
                "serviceTier": None,
                "approvalPolicy": {"granular": {"sandbox_approval": True}},
                "sandbox": {"type": "readOnly"},
                "activePermissionProfile": {"id": "restricted"},
                "isolatedDynamicTools": bool(params.get("isolatedDynamicTools")),
                "instructionSources": [],
            }
        if method == "thread/resume":
            return {"thread": {"id": "thr-wrong"}}
        if method == "thread/fork":
            return {"thread": {"id": "thr-2"}}
        raise AssertionError(method)

    client.request = fake_request

    with pytest.raises(ValueError, match="requires explicit base_instructions and developer_instructions"):
        client.start_thread_with_result(
            model="gpt-6.3-astra", model_provider="agentpark", provider_config={},
            cwd=".", sandbox="read-only", isolated_dynamic_tools=True,
        )

    with pytest.raises(ValueError, match="cannot be used with thread/resume"):
        client.start_thread_with_result(
            model="gpt-6.3-astra", model_provider="agentpark", provider_config={},
            cwd=".", sandbox="read-only", base_instructions="base", developer_instructions="dev",
            resume_thread_id="thr-1", isolated_dynamic_tools=True,
        )

    started = client.start_thread_with_result(
        model="gpt-6.3-astra", model_provider="agentpark", provider_config={},
        cwd=".", sandbox="read-only", base_instructions="base", developer_instructions="dev",
        reasoning_effort="high", service_tier="priority",
        disable_implicit_project_trust=True, isolated_dynamic_tools=True,
        dynamic_tools=[{"name": "inspect", "description": "inspect", "inputSchema": {"type": "object"}}],
    )
    assert started.thread_id == "thr-1" and started.isolated_dynamic_tools is True
    assert started.effective_reasoning_effort is None and started.effective_service_tier is None
    assert started.effective_approval_policy == {"granular": {"sandbox_approval": True}}
    assert started.effective_sandbox == {"type": "readOnly"}
    assert started.active_permission_profile == {"id": "restricted"}
    assert sent[0][1]["ephemeral"] is True and sent[0][1]["environments"] == []

    with pytest.raises(CodexAppServerError, match="expected 'thr-1'"):
        client.start_thread_with_result(
            model="gpt-6.3-astra", model_provider="agentpark", provider_config={},
            cwd=".", sandbox="read-only", resume_thread_id="thr-1",
        )

    forked = client.fork_thread("thr-1", sandbox="workspace-write", approval_policy="on-request", exclude_turns=False)
    assert forked == "thr-2"
    assert sent[2][1]["sandbox"] == "workspace-write" and sent[2][1]["excludeTurns"] is False


def test_jsonl_process_survives_non_utf8_stderr_on_windows(tmp_path):
    script = tmp_path / "noisy_acp.py"
    script.write_text(
        "import json, sys\n"
        "sys.stderr.buffer.write(b'\\xff\\xfe\\xb0\\xa1non-utf8-stderr\\n')\n"
        "sys.stderr.buffer.flush()\n"
        "line = sys.stdin.readline()\n"
        "msg = json.loads(line)\n"
        "sys.stdout.write(json.dumps({'jsonrpc': '2.0', 'id': msg['id'], 'result': {'ok': True}}) + '\\n')\n"
        "sys.stdout.flush()\n",
        encoding="utf-8",
    )
    proc = JsonlProcess([sys.executable, "-u", str(script)], cwd=str(tmp_path), env=None)
    try:
        proc.send({"jsonrpc": "2.0", "id": 1, "method": "ping", "params": {}})
        reply = proc.receive()
        assert reply["result"] == {"ok": True}
    finally:
        proc.close()
    assert any("non-utf8-stderr" in line for line in proc.errors)
