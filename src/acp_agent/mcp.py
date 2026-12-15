"""Translate session-scoped ACP MCP transports to native AgentPark definitions."""
from __future__ import annotations

from pathlib import Path
from urllib.parse import urlsplit

from nodes.agent_mcp_loader import load_mcp_server_definitions, McpServerLoadError


def _string(item: dict, key: str) -> str:
    value = item.get(key)
    if not isinstance(value, str) or not value.strip() or "\0" in value:
        raise ValueError(f"MCP server requires a non-empty {key}.")
    return value


def _pairs(server: dict, key: str) -> dict[str, str]:
    entries = server.get(key)
    if not isinstance(entries, list):
        raise ValueError(f"MCP server {key} must be an array.")
    result = {}
    names = set()
    for entry in entries:
        if not isinstance(entry, dict) or not isinstance(entry.get("value"), str):
            raise ValueError(f"MCP {key} entries must have a string name and value.")
        name, value = _string(entry, "name"), entry["value"]
        identity = name.casefold() if key == "headers" else name
        if identity in names:
            raise ValueError(f"Duplicate MCP {key} name: {name}")
        if "\0" in value or (key == "headers" and any(ch in name + value for ch in "\r\n")):
            raise ValueError(f"Invalid MCP {key} entry.")
        names.add(identity)
        result[name] = value
    return result


def parse_servers(servers: list[dict], cwd: str) -> dict[str, dict]:
    if not isinstance(servers, list):
        raise ValueError("mcpServers must be an array.")
    configs: dict[str, dict] = {}
    for server in servers:
        if not isinstance(server, dict):
            raise ValueError("Each MCP server must be an object.")
        name = _string(server, "name")
        if name in configs:
            raise ValueError(f"Duplicate MCP server: {name}")
        kind = server.get("type", "stdio")
        if kind == "stdio":
            args = server.get("args")
            if not isinstance(args, list) or any(not isinstance(a, str) or "\0" in a for a in args):
                raise ValueError("MCP stdio args must be an array of strings.")
            command = _string(server, "command")
            if not Path(command).is_absolute():
                raise ValueError("MCP stdio command must be an absolute executable path.")
            configs[name] = {
                "transport": "stdio", "command": command, "args": args,
                "env": _pairs(server, "env"), "cwd": cwd,
            }
        elif kind in ("http", "sse"):
            url = _string(server, "url")
            parts = urlsplit(url)
            if parts.scheme not in ("http", "https") or not parts.hostname:
                raise ValueError("MCP server requires an HTTP(S) URL.")
            configs[name] = {
                "transport": "streamable-http" if kind == "http" else "sse",
                "url": url, "headers": _pairs(server, "headers"),
            }
        else:
            raise ValueError(f"Unsupported MCP server transport: {kind!r}")
    try:
        load_mcp_server_definitions(list(configs), settings={"mcpServers": configs})
    except McpServerLoadError as exc:
        raise ValueError(str(exc)) from exc
    return configs


def validate_mcp_servers(servers: list[dict]) -> None:
    parse_servers(servers, "")
