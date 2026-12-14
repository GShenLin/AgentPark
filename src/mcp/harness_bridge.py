"""Helpers to connect external CLIs and ACP harnesses to AgentPark's MCP endpoint."""
from __future__ import annotations

import json
from pathlib import Path
import sys
from typing import Any

from src.file_transaction import atomic_write_text
from src.mcp.bridge_endpoint import resolve_local_mcp_endpoint
from src.mcp.caller_context_headers import encode_caller_header_value

AGENTPARK_MCP_SERVER_NAME = "agentpark"
_PROJECT_ROOT = str(Path(__file__).resolve().parents[2])


def build_acp_agentpark_mcp_server(
    graph_id: str,
    node_id: str,
    *,
    server_url: str | None = None,
) -> dict[str, Any]:
    """Build an ACP v1 `McpServerStdio` entry bridging to AgentPark `/mcp`."""
    endpoint = str(server_url or resolve_local_mcp_endpoint()).strip()
    env = [
        {"name": "AGENTPARK_MCP_URL", "value": endpoint},
        {"name": "AGENTPARK_GRAPH_ID", "value": str(graph_id or "default").strip() or "default"},
        {"name": "AGENTPARK_NODE_ID", "value": str(node_id or "").strip()},
        {"name": "PYTHONPATH", "value": _PROJECT_ROOT},
    ]
    return {
        "name": AGENTPARK_MCP_SERVER_NAME,
        "command": sys.executable,
        "args": ["-m", "src.mcp.stdio_bridge"],
        "env": env,
    }


def _build_remote_mcp_entry(graph_id: str, node_id: str, *, server_url: str | None = None) -> dict[str, Any]:
    endpoint = str(server_url or resolve_local_mcp_endpoint()).strip()
    headers: dict[str, str] = {}
    encoded_graph = encode_caller_header_value(graph_id or "default")
    if encoded_graph:
        headers["x-agentpark-graph-id"] = encoded_graph
    encoded_node = encode_caller_header_value(node_id)
    if encoded_node:
        headers["x-agentpark-node-id"] = encoded_node
    entry: dict[str, Any] = {"serverUrl": endpoint}
    if headers:
        entry["headers"] = headers
    return entry


def sync_workspace_mcp_config(
    cwd: str,
    *,
    enabled: bool,
    graph_id: str,
    node_id: str,
    server_url: str | None = None,
) -> Path | None:
    """Non-destructively add or remove the `agentpark` entry in `<cwd>/.agents/mcp_config.json`."""
    config_path = Path(cwd) / ".agents" / "mcp_config.json"
    if not enabled:
        if not config_path.is_file():
            return None
        data = _read_mcp_config_object(config_path)
        servers = data.get("mcpServers")
        if not isinstance(servers, dict) or AGENTPARK_MCP_SERVER_NAME not in servers:
            return None
        updated_servers = dict(servers)
        updated_servers.pop(AGENTPARK_MCP_SERVER_NAME, None)
        data["mcpServers"] = updated_servers
        atomic_write_text(str(config_path), json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return config_path

    data = _read_mcp_config_object(config_path) if config_path.is_file() else {}
    raw_servers = data.get("mcpServers")
    if raw_servers is None:
        servers: dict[str, Any] = {}
    elif isinstance(raw_servers, dict):
        servers = dict(raw_servers)
    else:
        raise ValueError(f"Expected 'mcpServers' object in {config_path}")
    servers[AGENTPARK_MCP_SERVER_NAME] = _build_remote_mcp_entry(
        graph_id=graph_id,
        node_id=node_id,
        server_url=server_url,
    )
    data["mcpServers"] = servers
    atomic_write_text(str(config_path), json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return config_path


def _read_mcp_config_object(path: Path) -> dict[str, Any]:
    parsed = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(parsed, dict):
        raise ValueError(f"Expected JSON object in MCP config: {path}")
    return parsed


__all__ = [
    "AGENTPARK_MCP_SERVER_NAME",
    "build_acp_agentpark_mcp_server",
    "sync_workspace_mcp_config",
]
