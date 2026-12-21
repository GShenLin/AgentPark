"""Stdio MCP server exposing one AgentPark toolset over line-delimited JSON-RPC 2.0."""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any, Callable, TextIO

from src.tool.tool_invocation import invoke_tool_function
from src.tool.tool_prompts import apply_tool_prompt
from src.tool.toolset_registry import exposed_mcp_toolset_definition, load_toolset_config, resolve_toolset
from src.workspace_settings import get_workspace_root


SERVER_NAME_PREFIX = "agentpark-toolset"
SERVER_VERSION = "1.0.0"
DEFAULT_PROTOCOL_VERSION = "2024-11-05"
_PROJECT_ROOT = str(Path(__file__).resolve().parents[2])


class _ToolsetMcpAgent:
    """Minimal agent context for executing AgentPark toolset callables via MCP."""

    def __init__(
        self,
        *,
        working_path: str = "",
        graph_id: str = "default",
        node_id: str = "",
        session_id: str = "default",
    ) -> None:
        resolved_cwd = str(working_path or "").strip() or os.getcwd()
        self.working_path = resolved_cwd
        self.graph_id = str(graph_id or "default").strip() or "default"
        self.node_id = str(node_id or "").strip()
        self.session_id = str(session_id or "default").strip() or "default"
        self.config: dict[str, Any] = {
            "working_path": resolved_cwd,
            "graph_id": self.graph_id,
            "node_id": self.node_id,
            "session_id": self.session_id,
        }


def build_toolset_stdio_mcp_config(
    toolset_name: str,
    *,
    description: str = "",
    working_path: str = "",
    graph_id: str = "default",
    node_id: str = "",
    session_id: str = "default",
    workspace_root: str | None = None,
) -> dict[str, Any]:
    """Build a standard AgentPark MCP server dict for one exposed toolset."""
    env: dict[str, str] = {
        "AGENTPARK_TOOLSET_NAME": str(toolset_name or "").strip(),
        "AGENTPARK_WORKSPACE_ROOT": str(workspace_root or get_workspace_root()).strip(),
        "AGENTPARK_GRAPH_ID": str(graph_id or "default").strip() or "default",
        "AGENTPARK_NODE_ID": str(node_id or "").strip(),
        "AGENTPARK_SESSION_ID": str(session_id or "default").strip() or "default",
        "PYTHONPATH": _PROJECT_ROOT,
        "PYTHONUTF8": "1",
        "PYTHONIOENCODING": "utf-8",
    }
    clean_cwd = str(working_path or "").strip()
    if clean_cwd:
        env["AGENTPARK_WORKING_PATH"] = clean_cwd
    config: dict[str, Any] = {
        "label": f"Toolset · {toolset_name}",
        "description": str(description or "").strip(),
        "transport": "stdio",
        "command": sys.executable,
        "args": ["-m", "src.mcp.toolset_stdio_server"],
        "env": env,
    }
    if clean_cwd:
        config["cwd"] = clean_cwd
    return config


def _to_mcp_tool(declaration: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    function = declaration.get("function", declaration)
    if not isinstance(function, dict):
        raise ValueError("Tool declaration must be an object.")
    name = str(function.get("name") or "").strip()
    if not name:
        raise ValueError("Tool declaration requires a non-empty name.")
    description = str(function.get("description") or "")
    parameters = function.get("parameters")
    input_schema = (
        dict(parameters)
        if isinstance(parameters, dict)
        else {"type": "object", "properties": {}}
    )
    if "type" not in input_schema:
        input_schema["type"] = "object"
    return name, {
        "name": name,
        "description": description,
        "inputSchema": input_schema,
    }


def _format_tool_result(result: Any) -> dict[str, Any]:
    if isinstance(result, str):
        return {"content": [{"type": "text", "text": result}], "isError": False}
    text = json.dumps(result, ensure_ascii=False, default=str)
    return {"content": [{"type": "text", "text": text}], "isError": False}


class ToolsetStdioMcpServer:
    """Line-delimited JSON-RPC 2.0 MCP server pinned to one exposed AgentPark toolset."""

    def __init__(
        self,
        toolset_name: str,
        *,
        working_path: str = "",
        graph_id: str = "default",
        node_id: str = "",
        session_id: str = "default",
        require_exposed: bool = True,
    ) -> None:
        self.toolset_name = str(toolset_name or "").strip()
        if not self.toolset_name:
            raise ValueError("AGENTPARK_TOOLSET_NAME is required for toolset MCP server.")
        exposed_meta = exposed_mcp_toolset_definition(self.toolset_name)
        if require_exposed and exposed_meta is None:
            raise ValueError(f"Toolset {self.toolset_name!r} is not exposed as an MCP server.")
        self.description = str((exposed_meta or {}).get("description") or "").strip()
        self.agent = _ToolsetMcpAgent(
            working_path=working_path,
            graph_id=graph_id,
            node_id=node_id,
            session_id=session_id,
        )
        prompt_overrides = load_toolset_config()["tool_prompts"]
        self._tools: list[dict[str, Any]] = []
        self._callables: dict[str, Callable[..., Any]] = {}
        for raw_declaration, callback in resolve_toolset(self.toolset_name):
            declaration = apply_tool_prompt(raw_declaration, prompt_overrides)
            name, mcp_tool = _to_mcp_tool(declaration)
            if name in self._callables and self._callables[name] is not callback:
                raise ValueError(f"Toolset {self.toolset_name!r} has conflicting callables for tool {name!r}.")
            if name not in self._callables:
                self._tools.append(mcp_tool)
            self._callables[name] = callback

    def _call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        callback = self._callables.get(name)
        if callback is None:
            raise KeyError(f"Unknown tool in toolset {self.toolset_name!r}: {name}")
        result = invoke_tool_function(callback, arguments, agent=self.agent)
        return _format_tool_result(result)

    def handle_message(self, message: dict[str, Any]) -> dict[str, Any] | None:
        request_id = message.get("id")
        has_id = "id" in message and request_id is not None
        method = message.get("method")
        params = message.get("params") if isinstance(message.get("params"), dict) else {}

        if not isinstance(method, str) or not method:
            if not has_id:
                return None
            return {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32600, "message": "Invalid JSON-RPC request."}}

        if method == "notifications/initialized" or method.startswith("notifications/"):
            return None

        if method == "initialize":
            requested_version = params.get("protocolVersion")
            version = (
                requested_version.strip()
                if isinstance(requested_version, str) and requested_version.strip()
                else DEFAULT_PROTOCOL_VERSION
            )
            result: dict[str, Any] = {
                "protocolVersion": version,
                "capabilities": {"tools": {}},
                "serverInfo": {
                    "name": f"{SERVER_NAME_PREFIX}-{self.toolset_name}",
                    "version": SERVER_VERSION,
                },
            }
            if self.description:
                result["instructions"] = self.description
            return {"jsonrpc": "2.0", "id": request_id, "result": result} if has_id else None

        if method == "ping":
            return {"jsonrpc": "2.0", "id": request_id, "result": {}} if has_id else None

        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": request_id, "result": {"tools": self._tools}} if has_id else None

        if method == "tools/call":
            tool_name = params.get("name")
            tool_args = params.get("arguments")
            if not isinstance(tool_name, str) or not tool_name.strip():
                return (
                    {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32602, "message": "tools/call requires tool name."}}
                    if has_id else None
                )
            if tool_args is None:
                tool_args = {}
            if not isinstance(tool_args, dict):
                return (
                    {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32602, "message": "tools/call arguments must be an object."}}
                    if has_id else None
                )
            try:
                call_result = self._call_tool(tool_name.strip(), tool_args)
            except KeyError as exc:
                return (
                    {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32602, "message": str(exc)}}
                    if has_id else None
                )
            except Exception as exc:
                call_result = {
                    "content": [{"type": "text", "text": json.dumps({"status": "error", "error": str(exc)}, ensure_ascii=False)}],
                    "isError": True,
                }
            return {"jsonrpc": "2.0", "id": request_id, "result": call_result} if has_id else None

        if not has_id:
            return None
        return {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32601, "message": f"Method not found: {method}"}}

    def handle_line(self, raw_line: str) -> str | None:
        line = str(raw_line or "").strip()
        if not line:
            return None
        try:
            parsed = json.loads(line)
        except json.JSONDecodeError as exc:
            return json.dumps({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": str(exc)}})
        if not isinstance(parsed, dict):
            return json.dumps({"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid JSON-RPC payload."}})
        reply = self.handle_message(parsed)
        return json.dumps(reply, ensure_ascii=False) if reply is not None else None

    def serve(self, stdin: TextIO | None = None, stdout: TextIO | None = None) -> int:
        if stdin is None and hasattr(sys.stdin, "reconfigure"):
            sys.stdin.reconfigure(encoding="utf-8")
        if stdout is None and hasattr(sys.stdout, "reconfigure"):
            sys.stdout.reconfigure(encoding="utf-8", newline="\n")
        if stdin is None and stdout is None and hasattr(sys.stderr, "reconfigure"):
            sys.stderr.reconfigure(encoding="utf-8", errors="backslashreplace")
        in_stream = stdin or sys.stdin
        out_stream = stdout or sys.stdout
        for line in in_stream:
            reply = self.handle_line(line)
            if reply is not None:
                out_stream.write(reply + "\n")
                out_stream.flush()
        return 0


def main() -> int:
    server = ToolsetStdioMcpServer(
        toolset_name=str(os.environ.get("AGENTPARK_TOOLSET_NAME") or ""),
        working_path=str(os.environ.get("AGENTPARK_WORKING_PATH") or ""),
        graph_id=str(os.environ.get("AGENTPARK_GRAPH_ID") or "default"),
        node_id=str(os.environ.get("AGENTPARK_NODE_ID") or ""),
        session_id=str(os.environ.get("AGENTPARK_SESSION_ID") or "default"),
    )
    return server.serve()


if __name__ == "__main__":
    raise SystemExit(main())
