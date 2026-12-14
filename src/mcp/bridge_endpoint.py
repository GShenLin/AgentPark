"""Runtime endpoint registry for AgentPark's local Companion MCP server."""
from __future__ import annotations

import os
import threading

_LOCK = threading.Lock()
_REGISTERED_ENDPOINT = ""


def register_local_mcp_endpoint(url: str) -> None:
    """Record the active HTTP URL of AgentPark's embedded `/mcp` server."""
    text = str(url or "").strip().rstrip("/")
    if not text:
        raise ValueError("MCP endpoint URL must be a non-empty string.")
    with _LOCK:
        global _REGISTERED_ENDPOINT
        _REGISTERED_ENDPOINT = text


def clear_local_mcp_endpoint() -> None:
    """Clear the runtime-registered MCP URL on server shutdown or tests."""
    with _LOCK:
        global _REGISTERED_ENDPOINT
        _REGISTERED_ENDPOINT = ""


def resolve_local_mcp_endpoint() -> str:
    """Return the active local `/mcp` URL from runtime registry or environment."""
    with _LOCK:
        if _REGISTERED_ENDPOINT:
            return _REGISTERED_ENDPOINT
    explicit = str(os.environ.get("AGENTPARK_MCP_URL") or "").strip().rstrip("/")
    if explicit:
        return explicit
    port = str(os.environ.get("AGENTPARK_SERVER_PORT") or "8766").strip() or "8766"
    return f"http://127.0.0.1:{port}/mcp"


__all__ = [
    "clear_local_mcp_endpoint",
    "register_local_mcp_endpoint",
    "resolve_local_mcp_endpoint",
]
