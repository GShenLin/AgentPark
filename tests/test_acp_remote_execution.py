"""Tests for local ACP Agent + remote workspace worker bridge."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from src.harness.acp_host import AcpClientRpcError
from src.harness.acp_remote_host import (
    RemoteAcpHostCapabilities,
    build_remote_acp_directive,
    inspect_remote_acp_workspace,
)
from src.harness.acp_sessions import resolve_acp_working_directory
from src.harness.adapters.acp_agent import Adapter
from src.harness.config import load_cli_request
from src.harness.contracts import HarnessContext
from src.mcp.harness_bridge import REMOTE_WORKSPACE_MCP_SERVER_NAME, build_acp_mcp_servers
from src.remote_workspace.inspection import ProjectInstructions, WorkspaceInspection
from src.remote_workspace.mcp_stdio_server import RemoteWorkspaceStdioMcpServer


def test_load_cli_request_acp_remote_uses_isolated_local_placeholder(tmp_path):
    node_dir = tmp_path / "node"
    node_dir.mkdir()
    config_path = node_dir / "config.json"
    remote_dir = r"D:\NonExistentRemote\JenkinsAgent"
    config = {
        "acp_config": {"target": "codex_acp", "selections": {}},
        "working_path": remote_dir,
        "remote_enabled": True,
        "remote_worker_id": "peer:" + ("a" * 64) + ":runtime:" + ("a" * 64),
        "instruction": "Be helpful.",
    }
    config_path.write_text(json.dumps(config), encoding="utf-8")

    req = load_cli_request("acp_agent", HarnessContext(str(config_path), str(node_dir), {}))
    assert req.remote_enabled is True
    assert req.remote_worker_id == config["remote_worker_id"]
    assert req.remote_working_path == remote_dir
    assert Path(req.cwd).is_dir()
    assert Path(req.cwd).name == "remote_workspace"
    assert list(Path(req.cwd).iterdir()) == []

    resolved = resolve_acp_working_directory(str(config_path), config)
    assert resolved == req.cwd

    servers = build_acp_mcp_servers(req)
    assert [s["name"] for s in servers] == [REMOTE_WORKSPACE_MCP_SERVER_NAME]
    env_map = {entry["name"]: entry["value"] for entry in servers[0]["env"]}
    assert env_map["AGENTPARK_REMOTE_WORKER_ID"] == config["remote_worker_id"]
    assert env_map["AGENTPARK_REMOTE_WORKING_PATH"] == remote_dir


def test_load_cli_request_remote_validation(tmp_path):
    node_dir = tmp_path / "node"
    node_dir.mkdir()
    config_path = node_dir / "config.json"
    ctx = HarnessContext(str(config_path), str(node_dir), {})

    with pytest.raises(ValueError, match="no remote device is bound"):
        load_cli_request("acp_agent", ctx, config_override={
            "acp_config": {"target": "codex_acp", "selections": {}},
            "remote_enabled": True,
            "remote_worker_id": "",
            "working_path": r"D:\JenkinsAgent",
        })

    with pytest.raises(ValueError, match="absolute path"):
        load_cli_request("acp_agent", ctx, config_override={
            "acp_config": {"target": "codex_acp", "selections": {}},
            "remote_enabled": True,
            "remote_worker_id": "worker-1",
            "working_path": "relative/path",
        })

    with pytest.raises(ValueError, match="does not support remote device execution"):
        load_cli_request("codex", ctx, config_override={
            "provider_id": "openai",
            "model": "gpt-5",
            "auth_mode": "provider",
            "remote_enabled": True,
            "remote_worker_id": "worker-1",
            "working_path": r"D:\JenkinsAgent",
        })


def test_remote_workspace_stdio_mcp_server_protocol_and_dispatch():
    recorded: list[dict] = []

    def fake_executor(payload: dict):
        recorded.append(payload)
        if payload["tool_name"] == "read_file":
            return json.dumps({"status": "success", "content": "remote hello"})
        if payload["tool_name"] == "execute_console_command":
            return json.dumps({"status": "success", "stdout": "ok\n", "returncode": 0})
        return json.dumps({"status": "success", "tool": payload["tool_name"]})

    server = RemoteWorkspaceStdioMcpServer(
        worker_id="peer:host:worker",
        working_path=r"D:\JenkinsAgent",
        executor=fake_executor,
    )

    init = server.handle_message({
        "jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "test"}},
    })
    assert init["result"]["protocolVersion"] == "2025-03-26"
    assert "tools" in init["result"]["capabilities"]
    assert server.handle_message({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None

    listed = server.handle_message({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    tool_names = {tool["name"] for tool in listed["result"]["tools"]}
    assert {
        "remote_read_file", "remote_write_file", "remote_apply_patch",
        "remote_list_files", "remote_search_text", "remote_execute_command",
        "remote_list_directories", "remote_inspect_workspace",
    } == tool_names

    read_reply = server.handle_message({
        "jsonrpc": "2.0", "id": 3, "method": "tools/call",
        "params": {"name": "remote_read_file", "arguments": {"file_path": "README.md", "start_line": 1}},
    })
    assert read_reply["result"]["isError"] is False
    assert "remote hello" in read_reply["result"]["content"][0]["text"]
    assert recorded[-1]["worker_id"] == "peer:host:worker"
    assert recorded[-1]["working_path"] == r"D:\JenkinsAgent"
    assert recorded[-1]["tool_name"] == "read_file"
    assert recorded[-1]["arguments"] == {"file_path": "README.md", "start_line": 1}

    cmd_reply = server.handle_message({
        "jsonrpc": "2.0", "id": 4, "method": "tools/call",
        "params": {"name": "remote_execute_command", "arguments": {"command": "dir", "timeout_seconds": 15}},
    })
    assert cmd_reply["result"]["isError"] is False
    assert recorded[-1]["tool_name"] == "execute_console_command"
    assert recorded[-1]["timeout_seconds"] == 15.0

    bad_arg = server.handle_message({
        "jsonrpc": "2.0", "id": 5, "method": "tools/call",
        "params": {"name": "remote_read_file", "arguments": {"file_path": "a.txt", "worker_id": "hijack"}},
    })
    assert bad_arg["result"]["isError"] is True
    assert "Unexpected arguments" in bad_arg["result"]["content"][0]["text"]

    unknown = server.handle_message({
        "jsonrpc": "2.0", "id": 6, "method": "tools/call",
        "params": {"name": "no_such_tool", "arguments": {}},
    })
    assert unknown["error"]["code"] == -32602


def test_remote_acp_host_capabilities_fs_and_terminal():
    calls: list[dict] = []

    def fake_executor(payload: dict, *, cancel_source=None):
        calls.append(payload)
        tool = payload["tool_name"]
        if tool == "read_file":
            return json.dumps({"status": "success", "content": "line1\nline2\n"})
        if tool == "write_file":
            return json.dumps({"status": "success"})
        if tool == "execute_console_command":
            return json.dumps({"status": "success", "stdout": "build passed", "stderr": "", "returncode": 0})
        raise AssertionError(f"Unexpected tool: {tool}")

    host = RemoteAcpHostCapabilities(
        "peer:host:worker",
        r"D:\JenkinsAgent",
        remote_platform="windows",
        executor=fake_executor,
    )
    try:
        read_res = host.handle_request("fs/read_text_file", {"path": r"D:\JenkinsAgent\src\app.py", "line": 1, "limit": 10})
        assert read_res == {"content": "line1\nline2\n"}
        assert calls[-1]["arguments"] == {"file_path": r"D:\JenkinsAgent\src\app.py", "start_line": 1, "end_line": 10}

        with pytest.raises(AcpClientRpcError) as exc_info:
            host.handle_request("fs/read_text_file", {"path": r"C:\Windows\win.ini"})
        assert exc_info.value.code == -32602

        write_res = host.handle_request("fs/write_text_file", {"path": r"D:\JenkinsAgent\out.txt", "content": "hi"})
        assert write_res == {}
        assert calls[-1]["tool_name"] == "write_file"

        created = host.handle_request("terminal/create", {"command": "pytest", "args": ["-q"], "cwd": r"D:\JenkinsAgent\sub"})
        tid = created["terminalId"]
        status = host.handle_request("terminal/wait_for_exit", {"terminalId": tid})
        assert status == {"exitCode": 0, "signal": None}
        out = host.handle_request("terminal/output", {"terminalId": tid})
        assert out["output"] == "build passed"
        assert out["exitStatus"] == {"exitCode": 0, "signal": None}
        assert calls[-1]["working_path"] == r"D:\JenkinsAgent\sub"
        assert host.handle_request("terminal/release", {"terminalId": tid}) == {}
    finally:
        host.close()


def test_remote_acp_adapter_end_to_end_with_fake_acp_process(tmp_path, monkeypatch):
    fake_cli = tmp_path / "fake_acp.py"
    fake_cli.write_text(
        """
import json, os, sys

def send(obj):
    sys.stdout.write(json.dumps(obj) + "\\n")
    sys.stdout.flush()

seen_mcp = None
for raw in sys.stdin:
    msg = json.loads(raw)
    mid = msg.get("id")
    method = msg.get("method")
    params = msg.get("params") or {}
    if method == "initialize":
        send({"jsonrpc": "2.0", "id": mid, "result": {"protocolVersion": 1, "agentCapabilities": {}}})
    elif method == "session/new":
        seen_mcp = params.get("mcpServers") or []
        send({"jsonrpc": "2.0", "id": mid, "result": {"sessionId": "sid-1"}})
    elif method == "session/prompt":
        # Exercise client reverse-RPC fs/read_text_file toward the remote worker!
        send({"jsonrpc": "2.0", "id": 99, "method": "fs/read_text_file",
              "params": {"path": r"D:\\JenkinsAgent\\hello.txt"}})
        reply = json.loads(sys.stdin.readline())
        content = reply["result"]["content"]
        prompt_text = params["prompt"][0]["text"]
        names = [s["name"] for s in (seen_mcp or [])]
        summary = json.dumps({"cwd": os.getcwd(), "mcp": names, "content": content,
                              "has_directive": "[Remote Workspace Mode]" in prompt_text,
                              "has_instructions": "Use remote build" in prompt_text})
        send({"jsonrpc": "2.0", "method": "session/update",
              "params": {"sessionId": "sid-1", "update": {"sessionUpdate": "agent_message_chunk",
                                                          "content": {"type": "text", "text": summary}}}})
        send({"jsonrpc": "2.0", "id": mid, "result": {"stopReason": "end_turn"}})
""",
        encoding="utf-8",
    )

    remote_calls: list[dict] = []

    def fake_remote_execute(payload: dict, *, cancel_source=None):
        remote_calls.append(payload)
        if payload["tool_name"] == "inspect_workspace":
            return WorkspaceInspection(
                working_path=r"D:\JenkinsAgent",
                platform="windows",
                shell="powershell",
                timezone="Asia/Shanghai",
                utc_offset_seconds=28800,
                project_instructions=ProjectInstructions(
                    directory=r"D:\JenkinsAgent",
                    paths=[r"D:\JenkinsAgent\AGENTS.md"],
                    text="Use remote build.",
                ),
            ).model_dump_json()
        if payload["tool_name"] == "read_file":
            return json.dumps({"status": "success", "content": "from-remote-host"})
        raise AssertionError(f"Unexpected remote tool: {payload}")

    monkeypatch.setattr("src.harness.acp_remote_host.execute_remote_request", fake_remote_execute)
    monkeypatch.setattr(Adapter, "launch_config", lambda self, req, ctx: ([sys.executable, str(fake_cli)], ("codex_acp", {})))

    node_dir = tmp_path / "node"
    node_dir.mkdir()
    config_path = node_dir / "config.json"
    config_path.write_text(
        json.dumps({
            "acp_config": {"target": "codex_acp", "selections": {}},
            "working_path": r"D:\JenkinsAgent",
            "remote_enabled": True,
            "remote_worker_id": "peer:" + ("b" * 64) + ":runtime:" + ("b" * 64),
            "instruction": "User custom instruction.",
        }),
        encoding="utf-8",
    )

    adapter = Adapter()
    try:
        response = adapter.run("check remote file", HarnessContext(str(config_path), str(node_dir), {"_leased_installation": "codex_acp"}))
        decoded = json.loads(response.text)
        assert decoded["mcp"] == [REMOTE_WORKSPACE_MCP_SERVER_NAME]
        assert decoded["content"] == "from-remote-host"
        assert decoded["has_directive"] is True
        assert decoded["has_instructions"] is True
        assert Path(decoded["cwd"]).name == "remote_workspace"
        assert [c["tool_name"] for c in remote_calls] == ["inspect_workspace", "read_file"]
    finally:
        adapter.close()
