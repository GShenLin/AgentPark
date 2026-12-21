"""Stdio MCP server exposing a single bound remote workspace over AgentPark's worker bridge."""
from __future__ import annotations

import json
import os
import sys
import uuid
from typing import Any, Callable, TextIO

from src.remote_workspace.client import execute_remote_request


SERVER_NAME = "agentpark-remote-workspace"
SERVER_VERSION = "1.0.0"
DEFAULT_PROTOCOL_VERSION = "2024-11-05"


def _tool_definitions(working_path: str) -> list[dict[str, Any]]:
    root_note = f" Paths are resolved on the remote device relative to {working_path!r} unless absolute."
    return [
        {
            "name": "remote_read_file",
            "description": "Read a text file from the bound remote workspace." + root_note,
            "inputSchema": {
                "type": "object",
                "properties": {
                    "file_path": {"type": "string", "description": "File path on the remote workspace."},
                    "start_line": {"type": "integer", "minimum": 1, "description": "1-based starting line number."},
                    "end_line": {"type": "integer", "minimum": 1, "description": "1-based inclusive ending line number."},
                },
                "required": ["file_path"],
                "additionalProperties": False,
            },
        },
        {
            "name": "remote_write_file",
            "description": "Write or append text content to a file in the bound remote workspace." + root_note,
            "inputSchema": {
                "type": "object",
                "properties": {
                    "file_path": {"type": "string", "description": "Target file path on the remote workspace."},
                    "content": {"type": "string", "description": "Text content to write."},
                    "encoding": {"type": "string", "description": "Text encoding (default utf-8)."},
                    "append": {"type": "boolean", "description": "Append instead of overwriting."},
                    "ensure_dir": {"type": "boolean", "description": "Create parent directories if missing."},
                },
                "required": ["file_path", "content"],
                "additionalProperties": False,
            },
        },
        {
            "name": "remote_apply_patch",
            "description": (
                "Apply a multi-file AgentPark patch (`*** Begin Patch` ... `*** End Patch`) "
                "on the bound remote workspace." + root_note
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "patch": {"type": "string", "description": "Patch payload in AgentPark apply_patch format."},
                    "encoding": {"type": "string", "description": "Text encoding (default utf-8)."},
                    "return_mode": {"type": "string", "enum": ["summary", "full"]},
                },
                "required": ["patch"],
                "additionalProperties": False,
            },
        },
        {
            "name": "remote_list_files",
            "description": "List files in the bound remote workspace (respecting ignore rules)." + root_note,
            "inputSchema": {
                "type": "object",
                "properties": {
                    "project_root": {"type": "string", "description": "Optional subdirectory on the remote workspace."},
                    "include_globs": {"type": "array", "items": {"type": "string"}},
                    "exclude_globs": {"type": "array", "items": {"type": "string"}},
                    "max_results": {"type": "integer", "minimum": 1, "maximum": 5000},
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "remote_search_text",
            "description": "Search text across files in the bound remote workspace using ripgrep." + root_note,
            "inputSchema": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Search text or regex pattern."},
                    "project_root": {"type": "string", "description": "Optional subdirectory on the remote workspace."},
                    "include_globs": {"type": "array", "items": {"type": "string"}},
                    "exclude_globs": {"type": "array", "items": {"type": "string"}},
                    "case_sensitive": {"type": "boolean"},
                    "fixed_strings": {"type": "boolean"},
                    "max_results": {"type": "integer", "minimum": 1, "maximum": 1000},
                },
                "required": ["query"],
                "additionalProperties": False,
            },
        },
        {
            "name": "remote_execute_command",
            "description": (
                f"Execute a console command on the bound remote device in working directory {working_path!r}."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "command": {"type": "string", "description": "Shell command to execute on the remote device."},
                    "timeout_seconds": {"type": "number", "exclusiveMinimum": 0, "maximum": 3600},
                },
                "required": ["command"],
                "additionalProperties": False,
            },
        },
        {
            "name": "remote_list_directories",
            "description": "List subdirectories on the bound remote device." + root_note,
            "inputSchema": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Remote directory path (empty uses remote working_path)."},
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "remote_inspect_workspace",
            "description": "Inspect the remote device's platform, shell, timezone, and project instructions.",
            "inputSchema": {
                "type": "object",
                "properties": {},
                "additionalProperties": False,
            },
        },
    ]


_TOOL_DISPATCH_MAP: dict[str, tuple[str, frozenset[str], float]] = {
    "remote_read_file": ("read_file", frozenset({"file_path", "start_line", "end_line"}), 30.0),
    "remote_write_file": ("write_file", frozenset({"file_path", "content", "encoding", "append", "ensure_dir"}), 30.0),
    "remote_apply_patch": ("apply_patch", frozenset({"patch", "encoding", "return_mode"}), 30.0),
    "remote_list_files": ("rg_list_files", frozenset({"project_root", "include_globs", "exclude_globs", "max_results"}), 30.0),
    "remote_search_text": (
        "rg_search_text",
        frozenset({"query", "project_root", "include_globs", "exclude_globs", "case_sensitive", "fixed_strings", "max_results"}),
        30.0,
    ),
    "remote_execute_command": ("execute_console_command", frozenset({"command", "timeout_seconds"}), 30.0),
    "remote_list_directories": ("list_directories", frozenset({"path"}), 15.0),
    "remote_inspect_workspace": ("inspect_workspace", frozenset(), 20.0),
}


class RemoteWorkspaceStdioMcpServer:
    """Line-delimited JSON-RPC 2.0 MCP server pinned to one remote worker and workspace."""

    def __init__(
        self,
        *,
        worker_id: str,
        working_path: str,
        executor: Callable[[dict[str, Any]], Any] | None = None,
    ) -> None:
        self.worker_id = str(worker_id or "").strip()
        self.working_path = str(working_path or "").strip()
        if not self.worker_id or not self.working_path:
            raise ValueError("worker_id and working_path are required for remote workspace MCP server.")
        self._executor = executor or execute_remote_request
        self._tools = _tool_definitions(self.working_path)

    def _call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        spec = _TOOL_DISPATCH_MAP.get(name)
        if spec is None:
            raise KeyError(f"Unknown remote workspace tool: {name}")
        remote_tool, allowed_keys, default_timeout = spec
        unknown = sorted(key for key in arguments if key not in allowed_keys)
        if unknown:
            raise ValueError(f"Unexpected arguments for {name}: {', '.join(unknown)}")
        forwarded_args = {key: value for key, value in arguments.items() if value is not None}
        timeout = default_timeout
        if name == "remote_execute_command" and "timeout_seconds" in forwarded_args:
            raw_timeout = forwarded_args["timeout_seconds"]
            if isinstance(raw_timeout, bool) or not isinstance(raw_timeout, (int, float)) or raw_timeout <= 0:
                raise ValueError("timeout_seconds must be a positive number.")
            timeout = max(1.0, min(30.0, float(raw_timeout)))
        if name == "remote_list_directories" and "path" not in forwarded_args:
            forwarded_args["path"] = self.working_path
        payload = {
            "task_id": uuid.uuid4().hex,
            "worker_id": self.worker_id,
            "tool_name": remote_tool,
            "arguments": forwarded_args,
            "working_path": self.working_path,
            "timeout_seconds": timeout,
        }
        result = self._executor(payload)
        text = result if isinstance(result, str) else json.dumps(result, ensure_ascii=False)
        return {"content": [{"type": "text", "text": text}], "isError": False}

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
            version = requested_version if isinstance(requested_version, str) and requested_version.strip() else DEFAULT_PROTOCOL_VERSION
            result = {
                "protocolVersion": version,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                "instructions": (
                    f"All tools in this server execute on the remote device in working directory {self.working_path}. "
                    "Use these tools for all file operations, searches, and shell commands targeting that workspace."
                ),
            }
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
    server = RemoteWorkspaceStdioMcpServer(
        worker_id=str(os.environ.get("AGENTPARK_REMOTE_WORKER_ID") or ""),
        working_path=str(os.environ.get("AGENTPARK_REMOTE_WORKING_PATH") or ""),
    )
    return server.serve()


if __name__ == "__main__":
    raise SystemExit(main())
