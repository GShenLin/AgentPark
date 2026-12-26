from __future__ import annotations

import os
import json
import re
from dataclasses import dataclass
from typing import Any, Iterable

from src.name_lists import NameListContract
from src.mcp.caller_context_headers import encode_caller_header_value
from src.workspace_settings import load_workspace_settings


MCP_SERVERS_CONFIG_KEYS = ("mcpServers",)
DEFAULT_MCP_SERVER_TOOL_RULES = {
    "asset-to-json": ("find_assets", "read_asset_json", "get_editor_context", "list_actors"),
}


@dataclass(frozen=True)
class McpServerDefinition:
    name: str
    label: str
    config: dict


class McpServerLoadError(RuntimeError):
    pass


MCP_SERVER_NAME_LIST = NameListContract(
    list_label="mcp_servers",
    item_label="MCP server names",
    error_type=McpServerLoadError,
)


def list_available_mcp_server_options(settings: dict | None = None) -> list[dict[str, str]]:
    servers = _read_mcp_server_config(settings)
    options: list[dict[str, str]] = []
    for name, config in servers.items():
        if not _is_valid_mcp_server_name(name):
            continue
        label = str((config or {}).get("label") or (config or {}).get("name") or name).strip() or name
        transport = str((config or {}).get("transport") or "").strip()
        if transport:
            label = f"{label} ({transport})"
        option: dict[str, str] = {"value": name, "label": label}
        description = str((config or {}).get("description") or "").strip()
        if description:
            option["description"] = description
        options.append(option)
    options.sort(key=lambda item: (item["label"].casefold(), item["value"].casefold()))
    return options


def load_mcp_server_definitions(values: object, *, settings: dict | None = None) -> list[McpServerDefinition]:
    names = MCP_SERVER_NAME_LIST.parse(values)
    if not names:
        return []

    servers = _read_mcp_server_config(settings)
    definitions: list[McpServerDefinition] = []
    for name in names:
        if not _is_valid_mcp_server_name(name):
            raise McpServerLoadError(f"invalid MCP server name: {name}")
        config = servers.get(name)
        if not isinstance(config, dict):
            raise McpServerLoadError(f"MCP server is not configured: {name}")
        label = str(config.get("label") or config.get("name") or name).strip() or name
        definitions.append(McpServerDefinition(name=name, label=label, config=dict(config)))
    return definitions


def render_mcp_server_context(servers: Iterable[McpServerDefinition]) -> str:
    server_list = list(servers or [])
    if not server_list:
        return ""
    lines = [
        "<mcp_servers>",
        "The following MCP servers are selected for this node. Their tools are exposed through provider-safe function names prefixed with mcp__<server>__ when tool listing succeeds.",
    ]
    for server in server_list:
        transport = str((server.config or {}).get("transport") or "").strip()
        lines.extend(
            [
                "<mcp_server>",
                f"<name>{_escape_tag_text(server.name)}</name>",
                f"<label>{_escape_tag_text(server.label)}</label>",
                f"<transport>{_escape_tag_text(transport)}</transport>",
                "</mcp_server>",
            ]
        )
    lines.append("</mcp_servers>")
    return "\n".join(lines)


def inject_mcp_server_context(
    agent: object,
    values: object,
    *,
    settings: dict | None = None,
    role: str = "system",
) -> list[McpServerDefinition]:
    servers = load_mcp_server_definitions(values, settings=settings)
    context = render_mcp_server_context(servers)
    if context:
        agent.Message(_context_role(role), context, persist=False)
    return servers


def register_mcp_server_tools(
    agent: object,
    values: object,
    *,
    settings: dict | None = None,
    defer_threshold: int | None = None,
) -> list[McpServerDefinition]:
    servers = load_mcp_server_definitions(values, settings=settings)
    if not servers:
        return []
    tools = getattr(agent, "tools", None)
    register = getattr(tools, "register_external_tool", None)
    if not callable(register):
        raise McpServerLoadError("agent does not support external MCP tool registration")
    tool_filter = build_mcp_tool_filter(selected_servers=[server.name for server in servers])
    from nodes.agent_mcp_runtime import materialize_mcp_server_tools
    from src.tool.deferred_tool_search import (
        DEFERRED_MCP_TOOL_THRESHOLD,
        DeferredToolRegistry,
        bind_deferred_tool_search,
    )

    materialized = list(materialize_mcp_server_tools(servers, tool_filter=tool_filter))
    threshold = DEFERRED_MCP_TOOL_THRESHOLD if defer_threshold is None else int(defer_threshold)
    register_deferred = getattr(tools, "register_deferred_tool", None)
    if threshold > 0 and len(materialized) > threshold and callable(register_deferred):
        registry = getattr(agent, "_agentpark_deferred_tools", None)
        if not isinstance(registry, DeferredToolRegistry):
            registry = DeferredToolRegistry()
        for materialized_tool in materialized:
            applied = register_deferred(materialized_tool.declaration, materialized_tool.callable)
            registry.add(applied)
        bind_deferred_tool_search(agent, registry)
    else:
        for materialized_tool in materialized:
            register(materialized_tool.declaration, materialized_tool.callable)
    return servers


def build_mcp_tool_filter(*, selected_servers: object = None):
    from nodes.agent_mcp_runtime import McpToolFilter

    return McpToolFilter(
        server_rules=_default_mcp_server_tool_rules(selected_servers),
    )


def with_mcp_caller_context(
    settings: dict | None,
    *,
    graph_id: object,
    node_id: object,
    working_path: object = "",
    session_id: object = "",
) -> dict:
    raw_settings = dict(settings if isinstance(settings, dict) else load_workspace_settings())
    graph_text = str(graph_id or "").strip()
    node_text = str(node_id or "").strip()
    working_text = str(working_path or "").strip()
    session_text = str(session_id or "").strip()
    if not graph_text and not node_text and not working_text and not session_text:
        if settings is None:
            raw_settings["mcpServers"] = _read_mcp_server_config(None)
        return raw_settings

    servers = _read_mcp_server_config(settings)
    next_servers: dict[str, dict[str, Any]] = {}
    for name, config in servers.items():
        next_config = dict(config)
        if name == "agentpark-companion":
            headers = next_config.get("headers")
            next_headers = dict(headers) if isinstance(headers, dict) else {}
            if graph_text:
                next_headers["x-agentpark-graph-id"] = encode_caller_header_value(graph_text)
            if node_text:
                next_headers["x-agentpark-node-id"] = encode_caller_header_value(node_text)
            next_config["headers"] = next_headers
        elif name.startswith("toolset.") and isinstance(next_config.get("env"), dict):
            next_env = dict(next_config["env"])
            if graph_text:
                next_env["AGENTPARK_GRAPH_ID"] = graph_text
            if node_text:
                next_env["AGENTPARK_NODE_ID"] = node_text
            if session_text:
                next_env["AGENTPARK_SESSION_ID"] = session_text
            if working_text:
                next_env["AGENTPARK_WORKING_PATH"] = working_text
                next_config["cwd"] = working_text
            next_config["env"] = next_env
        next_servers[name] = next_config
    raw_settings["mcpServers"] = next_servers
    return raw_settings


def merge_mcp_server_settings(
    extra_servers: dict[str, dict] | None,
    *,
    settings: dict | None = None,
) -> dict:
    raw_settings = dict(settings if isinstance(settings, dict) else load_workspace_settings())
    if not extra_servers:
        if settings is None:
            raw_settings["mcpServers"] = _read_mcp_server_config(None)
        return raw_settings

    merged_servers = _read_mcp_server_config(settings)
    for name, config in extra_servers.items():
        if name in merged_servers and _stable_json(merged_servers[name]) != _stable_json(config):
            raise McpServerLoadError(f"conflicting MCP server config: {name}")
        merged_servers[name] = dict(config)
    raw_settings["mcpServers"] = merged_servers
    return raw_settings


def _exposed_toolset_mcp_servers() -> dict[str, dict]:
    from src.mcp.toolset_stdio_server import build_toolset_stdio_mcp_config
    from src.tool.toolset_registry import list_exposed_mcp_toolsets

    servers: dict[str, dict] = {}
    for entry in list_exposed_mcp_toolsets():
        servers[entry["server_name"]] = build_toolset_stdio_mcp_config(
            entry["name"],
            description=entry["description"],
        )
    return servers


def _computer_use_mcp_servers() -> dict[str, dict]:
    from src.computer_use.complex_mcp.server import build_computer_use_complex_stdio_mcp_config
    from src.computer_use.mcp.server import build_computer_use_stdio_mcp_config

    servers: dict[str, dict] = {}
    for builder in (build_computer_use_stdio_mcp_config, build_computer_use_complex_stdio_mcp_config):
        server_name, config = builder()
        if server_name in servers:
            raise McpServerLoadError(f"conflicting built-in Computer Use MCP server name: {server_name}")
        servers[server_name] = config
    return servers


def _read_mcp_server_config(settings: dict | None = None) -> dict[str, dict]:
    raw_settings = settings if isinstance(settings, dict) else load_workspace_settings()
    servers: dict[str, dict] = {}
    for key in MCP_SERVERS_CONFIG_KEYS:
        value = raw_settings.get(key) if isinstance(raw_settings, dict) else None
        if isinstance(value, dict):
            servers = {str(name): dict(config) for name, config in value.items() if isinstance(config, dict)}
            break
    if settings is None:
        for server_name, config in _exposed_toolset_mcp_servers().items():
            if server_name in servers:
                raise McpServerLoadError(f"conflicting MCP server name with exposed toolset: {server_name}")
            servers[server_name] = config
        for server_name, config in _computer_use_mcp_servers().items():
            if server_name in servers:
                raise McpServerLoadError(f"conflicting MCP server name with built-in Computer Use MCP: {server_name}")
            servers[server_name] = config
    return servers


def _default_mcp_server_tool_rules(selected_servers: object) -> dict[str, frozenset[str]]:
    names = MCP_SERVER_NAME_LIST.parse(selected_servers)
    output: dict[str, frozenset[str]] = {}
    for server_name in names:
        rules = DEFAULT_MCP_SERVER_TOOL_RULES.get(server_name, ())
        if rules:
            output[server_name] = frozenset(f"{server_name}:{tool_name}" for tool_name in rules)
    return output


def _is_valid_mcp_server_name(value: str) -> bool:
    return bool(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", str(value or "")))


def _escape_tag_text(value: object) -> str:
    return str(value).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _context_role(value: object) -> str:
    role = str(value or "").strip().lower()
    if role in {"developer", "system"}:
        return role
    return "system"


def _stable_json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def parse_mcp_transport_name(config: dict[str, Any]) -> str:
    value = config.get("transport")
    if value is None or value == "":
        return "stdio"
    if not isinstance(value, str):
        raise McpServerLoadError("MCP server transport must be a string")
    return value.strip()


def parse_mcp_positive_float(value: Any, field: str) -> float:
    from src.value_parsing import parse_optional_float_value

    try:
        parsed = parse_optional_float_value(f"MCP field {field}", value, minimum_exclusive=0)
    except ValueError as exc:
        raise McpServerLoadError(str(exc)) from exc
    if parsed is None:
        raise McpServerLoadError(f"MCP field {field} must be a positive number")
    return parsed


def parse_mcp_timeout_seconds(config: dict[str, Any], key: str, default: float) -> float:
    value = config.get(key)
    return float(default) if value in (None, "") else parse_mcp_positive_float(value, key)


def parse_mcp_read_timeout(config: dict[str, Any]):
    from datetime import timedelta

    value = config.get("readTimeoutSeconds")
    return None if value in (None, "") else timedelta(seconds=parse_mcp_positive_float(value, "readTimeoutSeconds"))


def parse_mcp_optional_string(value: Any, field: str, server_name: str) -> str | None:
    if value in (None, ""):
        return None
    if not isinstance(value, str):
        raise McpServerLoadError(f"MCP server {server_name}: field {field} must be a string")
    return value.strip()


def parse_mcp_required_string(config: dict[str, Any], field: str, server_name: str) -> str:
    value = parse_mcp_optional_string(config.get(field), field, server_name)
    if not value:
        raise McpServerLoadError(f"MCP server {server_name}: field {field} is required")
    return value


def parse_mcp_string_list(value: Any, field: str, server_name: str) -> list[str]:
    if value in (None, ""):
        return []
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise McpServerLoadError(f"MCP server {server_name}: field {field} must be a string array")
    return list(value)


def parse_mcp_string_map_optional(value: Any, field: str, server_name: str) -> dict[str, str] | None:
    if value in (None, ""):
        return None
    if not isinstance(value, dict):
        raise McpServerLoadError(f"MCP server {server_name}: field {field} must be an object")
    result: dict[str, str] = {}
    for key, item in value.items():
        if not isinstance(key, str) or not isinstance(item, str):
            raise McpServerLoadError(f"MCP server {server_name}: field {field} must contain string values")
        result[key] = item
    return result
