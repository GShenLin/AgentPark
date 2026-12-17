"""Tests for AgentPark group MCP bridge and ACP Agent group integration."""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from src.agent_groups.contracts import CreateGroup
from src.agent_groups.membership import GroupMembership
from src.agent_groups.repository import GroupRepository
from src.harness.adapters.acp_agent import Adapter
from src.harness.config import load_cli_request
from src.harness.contracts import HarnessContext
from src.harness.events import HarnessEvents
from src.mcp.caller_context_headers import decode_caller_header_value
from src.mcp.harness_bridge import AGENTPARK_MCP_SERVER_NAME, build_acp_mcp_servers
from src.mcp.stdio_bridge import StdioMcpBridge, build_bridge_headers


def _create_team(graph_dir: Path):
    repo = GroupRepository(graph_dir)
    group = GroupMembership(repo).create(
        CreateGroup(
            name="Test Team",
            objective="Launch level and run playtest",
            members=[
                {"node_id": "ACP Agent", "role": "UE developer"},
                {"node_id": "DeepSeek", "role": "Playtester"},
            ],
            bounds={"x": 0, "y": 0, "width": 600, "height": 320},
        )
    )
    return repo, group


def test_stdio_bridge_handles_antigravity_discover_and_caller_headers():
    captured: list[dict] = []

    class FakeResponse:
        status_code = 200
        headers = {"content-type": "application/json"}
        content = json.dumps({
            "jsonrpc": "2.0",
            "id": 2,
            "result": {
                "tools": [
                    {"name": "listGroup"},
                    {"name": "dispatchGroupTask"},
                    {"name": "stop_node"},
                ]
            },
        }).encode("utf-8")

        def raise_for_status(self):
            return None

    class FakeTransport:
        def request(self, **kwargs):
            captured.append(kwargs)
            return FakeResponse()

    bridge = StdioMcpBridge(
        endpoint="http://127.0.0.1:8766/mcp",
        graph_id="default",
        node_id="ACP Agent",
        agent_session_id="sess-42",
        dispatch_id="disp-7",
        allowed_tools=("listGroup", "dispatchGroupTask"),
        transport=FakeTransport(),
    )

    # Antigravity probes server/discover first and expects -32601 fallback without hitting /mcp.
    discover_replies = bridge.forward_line(json.dumps({
        "jsonrpc": "2.0", "id": 1, "method": "server/discover", "params": {},
    }))
    assert len(discover_replies) == 1
    assert json.loads(discover_replies[0])["error"]["code"] == -32601
    assert captured == []

    # tools/list forwards identity headers and filters disallowed tools.
    list_replies = bridge.forward_line(json.dumps({
        "jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {},
    }))
    assert len(captured) == 1
    headers = captured[0]["headers"]
    assert decode_caller_header_value(headers["x-agentpark-graph-id"]) == "default"
    assert decode_caller_header_value(headers["x-agentpark-node-id"]) == "ACP Agent"
    assert decode_caller_header_value(headers["x-agentpark-session-id"]) == "sess-42"
    assert decode_caller_header_value(headers["x-agentpark-dispatch-id"]) == "disp-7"
    listed_names = [t["name"] for t in json.loads(list_replies[0])["result"]["tools"]]
    assert listed_names == ["listGroup", "dispatchGroupTask"]

    # Disallowed tool calls fail closed without forwarding.
    blocked_replies = bridge.forward_line(json.dumps({
        "jsonrpc": "2.0", "id": 3, "method": "tools/call",
        "params": {"name": "stop_node", "arguments": {}},
    }))
    assert json.loads(blocked_replies[0])["error"]["code"] == -32602
    assert len(captured) == 1

    # Helper header builder includes dispatch header when provided.
    built = build_bridge_headers(graph_id="g", node_id="n", agent_session_id="s", dispatch_id="d")
    assert decode_caller_header_value(built["x-agentpark-dispatch-id"]) == "d"


def test_acp_load_cli_request_attaches_agentpark_mcp_for_group_members(tmp_path):
    graph_dir = tmp_path / "default"
    node_dir = graph_dir / "ACP Agent"
    session_dir = node_dir / "sessions" / "sess1"
    session_dir.mkdir(parents=True)
    _, group = _create_team(graph_dir)

    config_path = node_dir / "config.json"
    config = {
        "node_id": "ACP Agent",
        "type_id": "acp_agent_node",
        "graph_id": "default",
        "working_path": str(tmp_path),
        "acp_config": {"target": "antigravity", "selections": {}},
        "instruction": "",
        "approval_mode": "yolo",
    }
    config_path.write_text(json.dumps(config), encoding="utf-8")

    # Both default node directory and task session subdirectory auto-connect AgentPark MCP.
    for active_dir in (node_dir, session_dir):
        req = load_cli_request(
            "acp_agent",
            HarnessContext(
                str(config_path),
                str(active_dir),
                {"session_id": "sess1", "active_group_dispatch_id": "disp-99"},
            ),
        )
        assert req.group_id == group.id
        assert Path(req.group_graph_dir) == graph_dir
        assert req.connect_agentpark_mcp is True
        servers = build_acp_mcp_servers(req)
        assert [s["name"] for s in servers] == [AGENTPARK_MCP_SERVER_NAME]
        env_map = {item["name"]: item["value"] for item in servers[0]["env"]}
        assert env_map["AGENTPARK_GRAPH_ID"] == "default"
        assert env_map["AGENTPARK_NODE_ID"] == "ACP Agent"
        assert env_map["AGENTPARK_SESSION_ID"] == "sess1"
        assert env_map["AGENTPARK_DISPATCH_ID"] == "disp-99"

    # Direct group_chat sessions do not attach board group context or force MCP.
    chat_req = load_cli_request(
        "acp_agent",
        HarnessContext(str(config_path), str(session_dir), {"group_chat_id": "chat-1"}),
    )
    assert chat_req.group_id == ""
    assert chat_req.connect_agentpark_mcp is False
    assert build_acp_mcp_servers(chat_req) == []

    # Non-member ACP node keeps connect_agentpark_mcp=False.
    outsider_dir = graph_dir / "Outsider"
    outsider_dir.mkdir()
    outsider_cfg = outsider_dir / "config.json"
    outsider_cfg.write_text(json.dumps({**config, "node_id": "Outsider"}), encoding="utf-8")
    outsider_req = load_cli_request("acp_agent", HarnessContext(str(outsider_cfg), str(outsider_dir), {}))
    assert outsider_req.group_id == ""
    assert outsider_req.connect_agentpark_mcp is False
    assert build_acp_mcp_servers(outsider_req) == []


def test_acp_adapter_passes_agentpark_mcp_and_injects_group_context_prompt(tmp_path, monkeypatch):
    graph_dir = tmp_path / "default"
    node_dir = graph_dir / "ACP Agent"
    node_dir.mkdir(parents=True)
    _, group = _create_team(graph_dir)

    config_path = node_dir / "config.json"
    config = {
        "node_id": "ACP Agent",
        "type_id": "acp_agent_node",
        "graph_id": "default",
        "working_path": str(tmp_path),
        "acp_config": {"target": "antigravity", "selections": {}},
        "instruction": "User custom instruction",
        "approval_mode": "yolo",
    }
    config_path.write_text(json.dumps(config), encoding="utf-8")
    req = load_cli_request(
        "acp_agent",
        HarnessContext(str(config_path), str(node_dir), {"session_id": "sess-1"}),
    )

    recorded: list[tuple[str, dict]] = []

    class FakeAcpClient:
        def __init__(self, argv, *, cwd, env, cancel_source=None, on_update=None, on_client_request=None, on_close=None):
            self.on_update = on_update
            self.on_close = on_close

        def is_alive(self):
            return True

        def request(self, method, params, **kwargs):
            recorded.append((method, params))
            if method == "initialize":
                return {"protocolVersion": 1, "agentCapabilities": {"promptCapabilities": {}}}
            if method == "session/new":
                return {"sessionId": "sid-1"}
            if method == "session/prompt":
                self.on_update({
                    "sessionId": "sid-1",
                    "update": {
                        "sessionUpdate": "agent_message_chunk",
                        "content": {"type": "text", "text": "Task dispatched."},
                    },
                })
                return {"stopReason": "end_turn"}
            raise AssertionError(f"Unexpected method: {method}")

        def close(self):
            if self.on_close:
                self.on_close()

    monkeypatch.setattr("src.harness.adapters.acp_agent.AcpClient", FakeAcpClient)

    adapter = Adapter()
    events = HarnessEvents("acp_agent", "acp:native", None)
    adapter.open(req, ["fake-agy"], {}, ("antigravity", {}), events)
    result = adapter.turn("Launch level and let DeepSeek test it.", req, events)
    adapter.close()

    assert result.text == "Task dispatched."
    new_params = next(params for method, params in recorded if method == "session/new")
    assert [s["name"] for s in new_params["mcpServers"]] == [AGENTPARK_MCP_SERVER_NAME]

    prompt_params = next(params for method, params in recorded if method == "session/prompt")
    prompt_text = prompt_params["prompt"][0]["text"]
    assert f'"group_id": "{group.id}"' in prompt_text
    assert '"your_node_id": "ACP Agent"' in prompt_text
    assert '"is_leader": true' in prompt_text
    assert '"DeepSeek"' in prompt_text
    assert "User custom instruction" in prompt_text
    assert "Launch level and let DeepSeek test it." in prompt_text
