"""Helpers to connect external CLIs and ACP harnesses to AgentPark's MCP endpoint."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import sys
from typing import Any
from urllib.parse import urlsplit

from nodes.agent_mcp_loader import (
    MCP_SERVER_NAME_LIST,
    McpServerDefinition,
    load_mcp_server_definitions,
    with_mcp_caller_context,
)
from src.file_transaction import atomic_write_text
from src.mcp.bridge_endpoint import resolve_local_mcp_endpoint
from src.mcp.caller_context_headers import encode_caller_header_value
from src.tool.toolset_registry import parse_toolset_mcp_server_name, resolve_toolset

AGENTPARK_MCP_SERVER_NAME = "agentpark"
REMOTE_WORKSPACE_MCP_SERVER_NAME = "remote_workspace"
_PROJECT_ROOT = str(Path(__file__).resolve().parents[2])


def build_stdio_agentpark_mcp_dict(
    graph_id: str,
    node_id: str,
    *,
    session_id: str = "default",
    dispatch_id: str = "",
    server_url: str | None = None,
) -> dict[str, Any]:
    """Build a standard dict-env stdio MCP server definition for Codex / Claude SDK."""
    endpoint = str(server_url or resolve_local_mcp_endpoint()).strip()
    env = {
        "AGENTPARK_MCP_URL": endpoint,
        "AGENTPARK_GRAPH_ID": str(graph_id or "default").strip() or "default",
        "AGENTPARK_NODE_ID": str(node_id or "").strip(),
        "AGENTPARK_SESSION_ID": str(session_id or "default").strip() or "default",
        "PYTHONPATH": _PROJECT_ROOT,
        "PYTHONUTF8": "1",
        "PYTHONIOENCODING": "utf-8",
    }
    clean_dispatch = str(dispatch_id or "").strip()
    if clean_dispatch:
        env["AGENTPARK_DISPATCH_ID"] = clean_dispatch
    return {
        "command": sys.executable,
        "args": ["-m", "src.mcp.stdio_bridge"],
        "env": env,
    }


def build_acp_agentpark_mcp_server(
    graph_id: str,
    node_id: str,
    *,
    session_id: str = "default",
    dispatch_id: str = "",
    server_url: str | None = None,
    protocol_version: int = 1,
) -> dict[str, Any]:
    """Build an ACP `McpServerStdio` entry bridging to AgentPark `/mcp`."""
    endpoint = str(server_url or resolve_local_mcp_endpoint()).strip()
    env = [
        {"name": "AGENTPARK_MCP_URL", "value": endpoint},
        {"name": "AGENTPARK_GRAPH_ID", "value": str(graph_id or "default").strip() or "default"},
        {"name": "AGENTPARK_NODE_ID", "value": str(node_id or "").strip()},
        {"name": "AGENTPARK_SESSION_ID", "value": str(session_id or "default").strip() or "default"},
        {"name": "PYTHONPATH", "value": _PROJECT_ROOT},
        {"name": "PYTHONUTF8", "value": "1"},
        {"name": "PYTHONIOENCODING", "value": "utf-8"},
    ]
    clean_dispatch = str(dispatch_id or "").strip()
    if clean_dispatch:
        env.append({"name": "AGENTPARK_DISPATCH_ID", "value": clean_dispatch})
    entry: dict[str, Any] = {
        "name": AGENTPARK_MCP_SERVER_NAME,
        "command": sys.executable,
        "args": ["-m", "src.mcp.stdio_bridge"],
        "env": env,
    }
    if protocol_version >= 2:
        entry["type"] = "stdio"
    return entry


def build_acp_remote_workspace_mcp_server(
    worker_id: str,
    working_path: str,
    *,
    server_port: int | str | None = None,
    protocol_version: int = 1,
) -> dict[str, Any]:
    """Build an ACP `McpServerStdio` entry exposing the node's bound remote workspace."""
    port = str(server_port or os.environ.get("AGENTPARK_SERVER_PORT") or "8766").strip() or "8766"
    env = [
        {"name": "AGENTPARK_SERVER_PORT", "value": port},
        {"name": "AGENTPARK_REMOTE_WORKER_ID", "value": str(worker_id or "").strip()},
        {"name": "AGENTPARK_REMOTE_WORKING_PATH", "value": str(working_path or "").strip()},
        {"name": "PYTHONPATH", "value": _PROJECT_ROOT},
        {"name": "PYTHONUTF8", "value": "1"},
        {"name": "PYTHONIOENCODING", "value": "utf-8"},
    ]
    entry: dict[str, Any] = {
        "name": REMOTE_WORKSPACE_MCP_SERVER_NAME,
        "command": sys.executable,
        "args": ["-m", "src.remote_workspace.mcp_stdio_server"],
        "env": env,
    }
    if protocol_version >= 2:
        entry["type"] = "stdio"
    return entry


def _acp_pairs(mapping: object, *, field_name: str, server_name: str) -> list[dict[str, str]]:
    if mapping in (None, ""):
        return []
    if not isinstance(mapping, dict):
        raise ValueError(f"MCP server {server_name}: {field_name} must be an object.")
    pairs: list[dict[str, str]] = []
    for key, value in mapping.items():
        if not isinstance(key, str) or not key.strip() or not isinstance(value, str):
            raise ValueError(f"MCP server {server_name}: {field_name} entries must map non-empty strings to strings.")
        pairs.append({"name": key, "value": value})
    return pairs


def _build_acp_http_stdio_bridge(
    name: str,
    url: str,
    headers: dict[str, str] | None,
    timeout_sec: object = None,
    *,
    protocol_version: int = 1,
) -> dict[str, Any]:
    env = [
        {"name": "AGENTPARK_MCP_URL", "value": url},
        {"name": "PYTHONPATH", "value": _PROJECT_ROOT},
        {"name": "PYTHONUTF8", "value": "1"},
        {"name": "PYTHONIOENCODING", "value": "utf-8"},
    ]
    if headers:
        env.append({"name": "AGENTPARK_MCP_HEADERS_JSON", "value": json.dumps(headers, ensure_ascii=False)})
    if timeout_sec not in (None, ""):
        env.append({"name": "AGENTPARK_MCP_TIMEOUT_SEC", "value": str(timeout_sec)})
    entry: dict[str, Any] = {
        "name": name,
        "command": sys.executable,
        "args": ["-m", "src.mcp.stdio_bridge"],
        "env": env,
    }
    if protocol_version >= 2:
        entry["type"] = "stdio"
    return entry


def build_acp_mcp_server_from_definition(
    definition: McpServerDefinition,
    *,
    mcp_capabilities: dict[str, Any] | None = None,
    protocol_version: int = 1,
) -> dict[str, Any]:
    """Translate an AgentPark MCP server definition to an ACP v1/v2 McpServer entry."""
    config = definition.config if isinstance(definition.config, dict) else {}
    raw_transport = config.get("transport")
    transport = "stdio" if raw_transport in (None, "") else str(raw_transport).strip()
    caps = mcp_capabilities if isinstance(mcp_capabilities, dict) else {}

    if transport == "stdio":
        raw_command = config.get("command")
        if not isinstance(raw_command, str) or not raw_command.strip():
            raise ValueError(f"MCP server {definition.name}: stdio transport requires command.")
        command = raw_command.strip()
        if not Path(command).is_absolute():
            resolved = shutil.which(command)
            if not resolved:
                raise ValueError(f"MCP server {definition.name}: command executable not found on PATH: {command}")
            command = str(Path(resolved).resolve())
        raw_args = config.get("args")
        if raw_args in (None, ""):
            args: list[str] = []
        elif isinstance(raw_args, list) and all(isinstance(item, str) for item in raw_args):
            args = list(raw_args)
        else:
            raise ValueError(f"MCP server {definition.name}: args must be an array of strings.")
        entry: dict[str, Any] = {
            "name": definition.name,
            "command": command,
            "args": args,
            "env": _acp_pairs(config.get("env"), field_name="env", server_name=definition.name),
        }
        if protocol_version >= 2:
            entry["type"] = "stdio"
        return entry

    if transport in ("streamable-http", "http", "sse"):
        raw_url = config.get("url")
        if not isinstance(raw_url, str) or not raw_url.strip():
            raise ValueError(f"MCP server {definition.name}: {transport} transport requires url.")
        url = raw_url.strip()
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise ValueError(f"MCP server {definition.name}: invalid HTTP(S) url: {url}")
        headers_raw = config.get("headers")
        header_pairs = _acp_pairs(headers_raw, field_name="headers", server_name=definition.name)
        headers_dict = {item["name"]: item["value"] for item in header_pairs}
        if transport in ("streamable-http", "http"):
            if caps.get("http") is True or isinstance(caps.get("http"), dict):
                return {
                    "type": "http",
                    "name": definition.name,
                    "url": url,
                    "headers": header_pairs,
                }
            return _build_acp_http_stdio_bridge(
                definition.name,
                url,
                headers_dict,
                timeout_sec=config.get("readTimeoutSeconds") or config.get("timeout"),
                protocol_version=protocol_version,
            )
        if protocol_version < 2 and caps.get("sse") is True:
            return {
                "type": "sse",
                "name": definition.name,
                "url": url,
                "headers": header_pairs,
            }
        raise ValueError(f"ACP target does not advertise SSE MCP capability required by {definition.name!r}.")

    raise ValueError(f"MCP server {definition.name}: unsupported transport {transport!r}.")


def _selected_acp_mcp_names(request: Any) -> list[str]:
    raw = getattr(request, "mcp_servers", None)
    if raw is None:
        return []
    if isinstance(raw, tuple):
        raw = list(raw)
    return list(MCP_SERVER_NAME_LIST.parse(raw))


def build_acp_mcp_servers(
    request: Any,
    *,
    mcp_capabilities: dict[str, Any] | None = None,
    settings: dict[str, Any] | None = None,
    protocol_version: int = 1,
) -> list[dict[str, Any]]:
    """Return all ACP MCP server definitions required by one CliRunRequest."""
    selected = _selected_acp_mcp_names(request)
    include_companion = (
        bool(getattr(request, "connect_agentpark_mcp", False))
        or AGENTPARK_MCP_SERVER_NAME in selected
    )
    servers: list[dict[str, Any]] = []
    seen_names: set[str] = set()

    if include_companion:
        servers.append(
            build_acp_agentpark_mcp_server(
                request.graph_id,
                request.node_instance_id,
                session_id=str(getattr(request, "session_id", "default") or "default"),
                dispatch_id=str(getattr(request, "active_group_dispatch_id", "") or ""),
                protocol_version=protocol_version,
            )
        )
        seen_names.add(AGENTPARK_MCP_SERVER_NAME)

    if getattr(request, "remote_enabled", False):
        servers.append(
            build_acp_remote_workspace_mcp_server(
                request.remote_worker_id,
                request.remote_working_path,
                protocol_version=protocol_version,
            )
        )
        seen_names.add(REMOTE_WORKSPACE_MCP_SERVER_NAME)

    extra_names = [name for name in selected if name != AGENTPARK_MCP_SERVER_NAME]
    if extra_names:
        resolved_settings = with_mcp_caller_context(
            settings,
            graph_id=getattr(request, "graph_id", "default"),
            node_id=getattr(request, "node_instance_id", ""),
            working_path=getattr(request, "cwd", ""),
            session_id=str(getattr(request, "session_id", "default") or "default"),
        )
        definitions = load_mcp_server_definitions(extra_names, settings=resolved_settings)
        for definition in definitions:
            if definition.name in seen_names:
                raise ValueError(f"Duplicate ACP MCP server name: {definition.name}")
            servers.append(
                build_acp_mcp_server_from_definition(
                    definition,
                    mcp_capabilities=mcp_capabilities,
                    protocol_version=protocol_version,
                )
            )
            seen_names.add(definition.name)
    return servers


def acp_mcp_config_fingerprint(request: Any, *, settings: dict[str, Any] | None = None) -> str:
    """Return a stable digest of selected MCP server definitions and exposed toolset members."""
    selected = _selected_acp_mcp_names(request)
    extra_names = [name for name in selected if name != AGENTPARK_MCP_SERVER_NAME]
    snapshot: list[Any] = [selected, bool(getattr(request, "connect_agentpark_mcp", False))]
    if extra_names:
        resolved_settings = with_mcp_caller_context(
            settings,
            graph_id=getattr(request, "graph_id", "default"),
            node_id=getattr(request, "node_instance_id", ""),
            working_path=getattr(request, "cwd", ""),
            session_id=str(getattr(request, "session_id", "default") or "default"),
        )
        definitions = load_mcp_server_definitions(extra_names, settings=resolved_settings)
        for definition in definitions:
            entry: dict[str, Any] = {"name": definition.name, "config": definition.config}
            toolset_name = parse_toolset_mcp_server_name(definition.name)
            if toolset_name is not None:
                entry["tools"] = [
                    decl.get("function", decl).get("name", "")
                    for decl, _ in resolve_toolset(toolset_name)
                ]
            snapshot.append(entry)
    return json.dumps(snapshot, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _build_remote_mcp_entry(
    graph_id: str,
    node_id: str,
    *,
    session_id: str = "default",
    server_url: str | None = None,
) -> dict[str, Any]:
    endpoint = str(server_url or resolve_local_mcp_endpoint()).strip()
    headers: dict[str, str] = {}
    encoded_graph = encode_caller_header_value(graph_id or "default")
    if encoded_graph:
        headers["x-agentpark-graph-id"] = encoded_graph
    encoded_node = encode_caller_header_value(node_id)
    if encoded_node:
        headers["x-agentpark-node-id"] = encoded_node
    encoded_session = encode_caller_header_value(session_id or "default")
    if encoded_session:
        headers["x-agentpark-session-id"] = encoded_session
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
    session_id: str = "default",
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
        session_id=session_id,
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
    "REMOTE_WORKSPACE_MCP_SERVER_NAME",
    "acp_mcp_config_fingerprint",
    "build_acp_agentpark_mcp_server",
    "build_acp_mcp_server_from_definition",
    "build_acp_mcp_servers",
    "build_acp_remote_workspace_mcp_server",
    "build_stdio_agentpark_mcp_dict",
    "sync_workspace_mcp_config",
]
