"""Tests for ACP node free MCP selection and exposed toolset MCP servers."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from nodes.acp_agent_node import Node as AcpAgentNode
from nodes.agent_mcp_loader import (
    McpServerLoadError,
    list_available_mcp_server_options,
    load_mcp_server_definitions,
    with_mcp_caller_context,
)
from src.harness.adapters import acp_agent
from src.harness.config import load_cli_request
from src.harness.contracts import HarnessContext
from src.harness.events import HarnessEvents
from src.mcp.harness_bridge import (
    AGENTPARK_MCP_SERVER_NAME,
    acp_mcp_config_fingerprint,
    build_acp_mcp_servers,
)
from src.mcp.stdio_bridge import StdioMcpBridge, build_bridge_headers
from src.mcp.toolset_stdio_server import ToolsetStdioMcpServer
from src.node_storage.node_config_schema import migrate_node_config
from src.tool import toolset_registry as registry


@pytest.fixture
def isolated_workspace(monkeypatch, tmp_path):
    monkeypatch.setenv("AGENTPARK_WORKSPACE_ROOT", str(tmp_path))
    config_dir = tmp_path / "config"
    config_dir.mkdir(parents=True, exist_ok=True)
    return tmp_path


def _write_toolsets(workspace: Path, payload: dict) -> None:
    (workspace / "config" / "toolsets.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def _write_workspace_settings(workspace: Path, payload: dict) -> None:
    (workspace / "config" / "config.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def test_toolset_expose_mcp_validation_and_discovery(isolated_workspace):
    with pytest.raises(ValueError, match="expose_mcp must be a boolean"):
        registry.validate_structure({
            "toolsets": {"demo": {"description": "", "tools": [], "expose_mcp": "true"}},
        })

    _write_toolsets(isolated_workspace, {
        "toolsets": {
            "read_only": {
                "description": "Read files safely",
                "tools": ["file_read_tools:read_file"],
                "expose_mcp": True,
            },
            "private_set": {
                "description": "Not exposed",
                "tools": ["file_read_tools:read_file"],
            },
        },
        "deleted_toolsets": [],
        "tool_prompts": {},
    })

    exposed = registry.list_exposed_mcp_toolsets()
    assert [item["name"] for item in exposed] == ["read_only"]
    assert exposed[0]["server_name"] == "toolset.read_only"

    _write_workspace_settings(isolated_workspace, {
        "mcpServers": {
            "docs": {"label": "Docs", "transport": "streamable-http", "url": "https://docs.example/mcp"},
        }
    })
    options = list_available_mcp_server_options()
    by_value = {opt["value"]: opt for opt in options}
    assert "docs" in by_value
    assert "toolset.read_only" in by_value
    assert "toolset.private_set" not in by_value
    assert by_value["toolset.read_only"]["description"] == "Read files safely"

    # Explicit settings dict stays isolated from workspace exposed toolsets.
    assert list_available_mcp_server_options({"mcpServers": {}}) == []

    # Conflicting explicit name fails loudly.
    _write_workspace_settings(isolated_workspace, {
        "mcpServers": {"toolset.read_only": {"transport": "stdio", "command": sys.executable}},
    })
    with pytest.raises(McpServerLoadError, match="conflicting MCP server name"):
        list_available_mcp_server_options()


def test_toolset_stdio_mcp_server_protocol_and_execution(isolated_workspace):
    sample = isolated_workspace / "hello.txt"
    sample.write_text("line one\nline two\n", encoding="utf-8")
    _write_toolsets(isolated_workspace, {
        "toolsets": {
            "reader": {
                "description": "Workspace reader tools",
                "tools": ["file_read_tools:read_file"],
                "expose_mcp": True,
            },
            "hidden": {
                "description": "Hidden",
                "tools": ["file_read_tools:read_file"],
            },
        },
        "tool_prompts": {"read_file": "Custom read_file description"},
    })

    with pytest.raises(ValueError, match="not exposed as an MCP server"):
        ToolsetStdioMcpServer("hidden", working_path=str(isolated_workspace))

    server = ToolsetStdioMcpServer("reader", working_path=str(isolated_workspace), node_id="ACP1")
    init = server.handle_message({
        "jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {"protocolVersion": "2025-03-26", "capabilities": {}},
    })
    assert init["result"]["protocolVersion"] == "2025-03-26"
    assert init["result"]["serverInfo"]["name"] == "agentpark-toolset-reader"
    assert init["result"]["instructions"] == "Workspace reader tools"
    assert server.handle_message({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None
    assert server.handle_message({"jsonrpc": "2.0", "id": 2, "method": "ping"})["result"] == {}
    assert server.handle_message({"jsonrpc": "2.0", "id": 3, "method": "server/discover"})["error"]["code"] == -32601

    listed = server.handle_message({"jsonrpc": "2.0", "id": 4, "method": "tools/list"})["result"]["tools"]
    assert [tool["name"] for tool in listed] == ["read_file"]
    assert listed[0]["description"] == "Custom read_file description"

    called = server.handle_message({
        "jsonrpc": "2.0", "id": 5, "method": "tools/call",
        "params": {"name": "read_file", "arguments": {"file_path": str(sample)}},
    })["result"]
    assert called["isError"] is False
    assert "line one" in called["content"][0]["text"]

    missing = server.handle_message({
        "jsonrpc": "2.0", "id": 6, "method": "tools/call",
        "params": {"name": "unknown_tool", "arguments": {}},
    })
    assert missing["error"]["code"] == -32602


def test_toolset_stdio_mcp_server_subprocess_roundtrip(isolated_workspace):
    sample = isolated_workspace / "sub.txt"
    sample.write_text("subprocess ok", encoding="utf-8")
    _write_toolsets(isolated_workspace, {
        "toolsets": {
            "reader": {
                "description": "Subprocess reader",
                "tools": ["file_read_tools:read_file"],
                "expose_mcp": True,
            },
        },
    })
    env = os.environ.copy()
    env.update({
        "AGENTPARK_TOOLSET_NAME": "reader",
        "AGENTPARK_WORKSPACE_ROOT": str(isolated_workspace),
        "AGENTPARK_WORKING_PATH": str(isolated_workspace),
        "PYTHONPATH": str(Path(__file__).resolve().parents[1]),
        "PYTHONUTF8": "1",
    })
    stdin_payload = "\n".join([
        json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}),
        json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}),
        json.dumps({
            "jsonrpc": "2.0", "id": 3, "method": "tools/call",
            "params": {"name": "read_file", "arguments": {"file_path": str(sample)}},
        }),
    ]) + "\n"
    completed = subprocess.run(
        [sys.executable, "-m", "src.mcp.toolset_stdio_server"],
        input=stdin_payload,
        text=True,
        capture_output=True,
        env=env,
        encoding="utf-8",
        timeout=30,
        check=True,
    )
    replies = [json.loads(line) for line in completed.stdout.splitlines() if line.strip()]
    assert [r["id"] for r in replies] == [1, 2, 3]
    assert [t["name"] for t in replies[1]["result"]["tools"]] == ["read_file"]
    assert "subprocess ok" in replies[2]["result"]["content"][0]["text"]


def test_acp_node_schema_migration_and_mcp_selection(isolated_workspace):
    _write_workspace_settings(isolated_workspace, {
        "mcpServers": {
            "docs_http": {
                "label": "Docs HTTP",
                "transport": "streamable-http",
                "url": "https://docs.example/mcp",
                "headers": {"Authorization": "Bearer secret"},
            },
            "events_sse": {
                "label": "Events SSE",
                "transport": "sse",
                "url": "https://events.example/sse",
            },
            "local_stdio": {
                "label": "Local Stdio",
                "transport": "stdio",
                "command": sys.executable,
                "args": ["-c", "pass"],
                "env": {"DEMO": "1"},
            },
        }
    })
    _write_toolsets(isolated_workspace, {
        "toolsets": {
            "reader": {
                "description": "Read tools",
                "tools": ["file_read_tools:read_file"],
                "expose_mcp": True,
            },
        },
    })

    # Node schema drops connect_agentpark_mcp and exposes mcp_servers with built-in + workspace + exposed toolset.
    node = AcpAgentNode()
    assert "connect_agentpark_mcp" not in node.config_defaults
    assert node.config_defaults["mcp_servers"] == []
    schema = node.get_config_schema({"mcp_servers": [AGENTPARK_MCP_SERVER_NAME, "toolset.reader"]})
    assert "connect_agentpark_mcp" not in schema
    option_values = [opt["value"] for opt in schema["mcp_servers"]["options"]]
    assert option_values[0] == AGENTPARK_MCP_SERVER_NAME
    assert {"docs_http", "events_sse", "local_stdio", "toolset.reader"}.issubset(option_values)

    # Legacy config migration moves connect_agentpark_mcp=True into mcp_servers.
    migrated = migrate_node_config(
        {"type_id": "acp_agent_node", "connect_agentpark_mcp": True, "mcp_servers": ["docs_http"]},
        "config.json",
    )
    assert "connect_agentpark_mcp" not in migrated
    assert migrated["mcp_servers"] == [AGENTPARK_MCP_SERVER_NAME, "docs_http"]

    # Translation respects target mcpCapabilities (direct HTTP/SSE vs stdio bridge fallback).
    node_dir = isolated_workspace / "graph" / "ACP1"
    node_dir.mkdir(parents=True)
    cfg_path = node_dir / "config.json"
    cfg_path.write_text(json.dumps({
        "node_id": "ACP1",
        "type_id": "acp_agent_node",
        "graph_id": "default",
        "working_path": str(isolated_workspace),
        "acp_config": {"target": "codex_acp", "selections": {}},
        "mcp_servers": [AGENTPARK_MCP_SERVER_NAME, "docs_http", "local_stdio", "toolset.reader"],
    }), encoding="utf-8")

    req = load_cli_request("acp_agent", HarnessContext(str(cfg_path), str(node_dir), {"session_id": "s1"}))
    assert req.connect_agentpark_mcp is True
    assert req.mcp_servers == (AGENTPARK_MCP_SERVER_NAME, "docs_http", "local_stdio", "toolset.reader")

    # Target advertising HTTP gets native HTTP entry.
    with_http = build_acp_mcp_servers(req, mcp_capabilities={"http": True, "sse": True})
    by_name = {item["name"]: item for item in with_http}
    assert list(by_name) == [AGENTPARK_MCP_SERVER_NAME, "docs_http", "local_stdio", "toolset.reader"]
    assert by_name["docs_http"] == {
        "type": "http",
        "name": "docs_http",
        "url": "https://docs.example/mcp",
        "headers": [{"name": "Authorization", "value": "Bearer secret"}],
    }
    assert by_name["local_stdio"]["command"] == sys.executable
    assert by_name["local_stdio"]["env"] == [{"name": "DEMO", "value": "1"}]
    toolset_env = {entry["name"]: entry["value"] for entry in by_name["toolset.reader"]["env"]}
    assert toolset_env["AGENTPARK_TOOLSET_NAME"] == "reader"
    assert toolset_env["AGENTPARK_WORKING_PATH"] == str(isolated_workspace)
    assert toolset_env["AGENTPARK_NODE_ID"] == "ACP1"

    # Target without HTTP capability bridges streamable-http through StdioMcpBridge.
    without_http = build_acp_mcp_servers(req, mcp_capabilities={})
    bridged_http = next(item for item in without_http if item["name"] == "docs_http")
    assert bridged_http["command"] == sys.executable
    assert bridged_http["args"] == ["-m", "src.mcp.stdio_bridge"]
    bridge_env = {entry["name"]: entry["value"] for entry in bridged_http["env"]}
    assert bridge_env["AGENTPARK_MCP_URL"] == "https://docs.example/mcp"
    assert json.loads(bridge_env["AGENTPARK_MCP_HEADERS_JSON"]) == {"Authorization": "Bearer secret"}

    # SSE without sse capability raises an explicit error instead of silently dropping.
    sse_req = load_cli_request(
        "acp_agent",
        HarnessContext(str(cfg_path), str(node_dir), {}),
        config_override={
            "acp_config": {"target": "codex_acp", "selections": {}},
            "working_path": str(isolated_workspace),
            "mcp_servers": ["events_sse"],
        },
    )
    with pytest.raises(ValueError, match="SSE MCP capability"):
        build_acp_mcp_servers(sse_req, mcp_capabilities={})
    sse_ok = build_acp_mcp_servers(sse_req, mcp_capabilities={"sse": True})
    assert sse_ok[0]["type"] == "sse"

    # Fingerprint changes when an exposed toolset's tools change.
    fp1 = acp_mcp_config_fingerprint(req)
    _write_toolsets(isolated_workspace, {
        "toolsets": {
            "reader": {
                "description": "Read tools",
                "tools": ["file_read_tools:read_file", "file_write_tools:write_file"],
                "expose_mcp": True,
            },
        },
    })
    fp2 = acp_mcp_config_fingerprint(req)
    assert fp1 != fp2


def test_stdio_bridge_forwards_extra_headers():
    headers = build_bridge_headers(extra_headers={"Authorization": "Bearer tok", "X-Custom": "1"})
    assert headers["Authorization"] == "Bearer tok"
    assert headers["X-Custom"] == "1"
    assert headers["Content-Type"] == "application/json"

    captured: list[dict] = []

    class FakeResp:
        status_code = 200
        headers = {"content-type": "application/json"}
        content = json.dumps({"jsonrpc": "2.0", "id": 1, "result": {}}).encode("utf-8")

        def raise_for_status(self):
            return None

    class FakeTransport:
        def request(self, **kwargs):
            captured.append(kwargs)
            return FakeResp()

    bridge = StdioMcpBridge(
        endpoint="https://docs.example/mcp",
        extra_headers={"Authorization": "Bearer tok"},
        transport=FakeTransport(),
    )
    bridge.forward_line(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}))
    assert captured[0]["headers"]["Authorization"] == "Bearer tok"


def test_acp_adapter_passes_target_mcp_capabilities_into_session_new(isolated_workspace, monkeypatch):
    _write_workspace_settings(isolated_workspace, {
        "mcpServers": {
            "docs_http": {"transport": "streamable-http", "url": "https://docs.example/mcp"},
        }
    })
    recorded: list[tuple[str, dict]] = []

    class FakeClient:
        def __init__(self, argv, *, cwd, env, cancel_source=None, on_update=None, on_client_request=None, on_close=None):
            self.on_close = on_close

        def is_alive(self):
            return True

        def request(self, method, params, **kwargs):
            recorded.append((method, params))
            if method == "initialize":
                return {
                    "protocolVersion": 1,
                    "agentCapabilities": {"mcpCapabilities": {"http": True}, "promptCapabilities": {}},
                }
            if method == "session/new":
                return {"sessionId": "sid-http"}
            raise AssertionError(method)

        def close(self):
            if self.on_close:
                self.on_close()

    monkeypatch.setattr(acp_agent, "AcpClient", FakeClient)
    req = SimpleNamespace(
        state_dir=isolated_workspace / "state",
        cwd=str(isolated_workspace),
        cancel_source=None,
        connect_agentpark_mcp=False,
        mcp_servers=("docs_http",),
        graph_id="default",
        node_instance_id="ACP1",
        session_id="default",
    )
    req.state_dir.mkdir(parents=True)
    adapter = acp_agent.Adapter()
    adapter.open(req, [], {}, ("opencode", {}), HarnessEvents("acp_agent", "acp:native", None))
    adapter.close()
    new_params = next(params for method, params in recorded if method == "session/new")
    assert new_params["mcpServers"] == [{
        "type": "http",
        "name": "docs_http",
        "url": "https://docs.example/mcp",
        "headers": [],
    }]
