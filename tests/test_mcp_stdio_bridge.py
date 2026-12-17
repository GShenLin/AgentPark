from __future__ import annotations

import io
import json

from src.mcp.bridge_endpoint import (
    clear_local_mcp_endpoint,
    register_local_mcp_endpoint,
    resolve_local_mcp_endpoint,
)
from src.mcp.harness_bridge import build_acp_agentpark_mcp_server, sync_workspace_mcp_config
from src.mcp.stdio_bridge import StdioMcpBridge
from src.providers.curl_types import CurlResponse


def test_bridge_endpoint_registry_priority(monkeypatch):
    clear_local_mcp_endpoint()
    monkeypatch.delenv("AGENTPARK_MCP_URL", raising=False)
    monkeypatch.setenv("AGENTPARK_SERVER_PORT", "9123")
    assert resolve_local_mcp_endpoint() == "http://127.0.0.1:9123/mcp"
    monkeypatch.setenv("AGENTPARK_MCP_URL", "http://127.0.0.1:9555/mcp/")
    assert resolve_local_mcp_endpoint() == "http://127.0.0.1:9555/mcp"
    register_local_mcp_endpoint("http://127.0.0.1:8766/mcp/")
    assert resolve_local_mcp_endpoint() == "http://127.0.0.1:8766/mcp"
    clear_local_mcp_endpoint()


def test_stdio_bridge_forwards_json_sse_and_caller_headers(monkeypatch):
    captured = []

    def fake_request(self, *, url, method="GET", headers=None, body=None, timeout_sec=180.0, **kwargs):
        captured.append((url, method, dict(headers or {}), body.decode("utf-8") if body else ""))
        req = json.loads(body.decode("utf-8"))
        if req["method"] == "initialize":
            return CurlResponse(
                json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": {"protocolVersion": "2025-03-26"}}),
                200,
                headers={"content-type": "application/json", "mcp-session-id": "sess-xyz"},
            )
        if req["method"] == "notifications/initialized":
            return CurlResponse("", 202)
        sse_body = 'event: message\ndata: {"jsonrpc":"2.0","id":2,"result":{"tools":[]}}\n\n'
        return CurlResponse(
            sse_body,
            200,
            headers={"content-type": "text/event-stream"},
        )

    monkeypatch.setattr("src.mcp.stdio_bridge.CurlHttpTransport.request", fake_request)

    bridge = StdioMcpBridge(endpoint="http://127.0.0.1:8766/mcp", graph_id="图谱A", node_id="节点1")
    stdin = io.StringIO(
        '{"jsonrpc":"2.0","id":1,"method":"initialize"}\n'
        '{"jsonrpc":"2.0","method":"notifications/initialized"}\n'
        '{"jsonrpc":"2.0","id":2,"method":"tools/list"}\n'
    )
    stdout = io.StringIO()
    assert bridge.serve(stdin=stdin, stdout=stdout) == 0

    lines = [json.loads(line) for line in stdout.getvalue().splitlines() if line.strip()]
    assert len(lines) == 2
    assert lines[0]["id"] == 1
    assert lines[1]["result"] == {"tools": []}
    assert captured[0][0] == "http://127.0.0.1:8766/mcp/"
    assert captured[0][2]["x-agentpark-graph-id"].startswith("utf8b64:")
    assert captured[2][2]["mcp-session-id"] == "sess-xyz"


def test_acp_and_workspace_mcp_bridge_helpers(tmp_path):
    acp_entry = build_acp_agentpark_mcp_server("g-main", "node-9", server_url="http://127.0.0.1:8766/mcp")
    assert acp_entry["name"] == "agentpark"
    assert acp_entry["args"] == ["-m", "src.mcp.stdio_bridge"]

    path = sync_workspace_mcp_config(
        str(tmp_path),
        enabled=True,
        graph_id="g-main",
        node_id="node-9",
        server_url="http://127.0.0.1:8766/mcp",
    )
    assert path == tmp_path / ".agents" / "mcp_config.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["mcpServers"]["agentpark"]["serverUrl"] == "http://127.0.0.1:8766/mcp"
