"""Thin Stdio MCP server exposing AgentPark Computer Use (desktop UI + 60Hz/125Hz live gameplay)."""
from .recorder import AsyncMp4Recorder
from .runtime import ComputerUseMcpRuntime
from .schemas import build_tool_definitions
from .server import ComputerUseStdioMcpServer, build_computer_use_stdio_mcp_config, main

__all__ = [
    'AsyncMp4Recorder',
    'ComputerUseMcpRuntime',
    'ComputerUseStdioMcpServer',
    'build_computer_use_stdio_mcp_config',
    'build_tool_definitions',
    'main',
]
