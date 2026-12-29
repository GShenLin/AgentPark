"""Tool authorization and interaction callbacks supplied by the live Agent host."""
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING

from src.tool.tool_call_protocol import ToolCallEnvelope

if TYPE_CHECKING:
    from src.permissions.pre_tool_use import PreToolUsePipeline
    from src.tool.base_tool import BaseTool


@dataclass(frozen=True)
class AgentHost:
    authorize_tool_call: Callable[[ToolCallEnvelope, Callable | None], bool]
    interact: Callable[[dict], dict]
    mcp_servers: dict[str, dict]
    register_tools: Callable[["BaseTool"], None]
    additional_directories: tuple[str, ...]
    pre_tool_use: "PreToolUsePipeline | None" = None
