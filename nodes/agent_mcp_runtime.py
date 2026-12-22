from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, Callable, Iterable

import anyio

from nodes.agent_mcp_loader import McpServerDefinition, McpServerLoadError
from nodes.agent_mcp_results import compact_mcp_tool_result, exception_summary, normalize_mcp_call_result
from src.mcp.lifecycle import mark_mcp_failed, mark_mcp_ready, mark_mcp_starting
from src.mcp.mcp_tasks import extract_mcp_task_handle, follow_mcp_task_async, send_mcp_task_rpc, server_supports_mcp_tasks, validate_mcp_tool_result
from src.mcp.tool_list_cache import DEFAULT_MCP_TOOL_LIST_TTL_SECONDS, cached_mcp_tool_list
from src.runtime_cancellation import CancellationRequested, current_tool_call_cancel_source, is_cancel_requested
from src.tool.tool_execution_result import build_error_result
from src.tool.tool_tasks import report_tool_progress
from src.value_parsing import parse_optional_float_value


@dataclass(frozen=True)
class McpMaterializedTool:
    server_name: str
    remote_tool_name: str
    function_name: str
    declaration: dict[str, Any]
    callable: Callable[..., Any]


@dataclass(frozen=True)
class McpToolFilter:
    server_rules: dict[str, frozenset[str]] | None = None

    def allows(self, *, server_name: str, remote_tool_name: str, function_name: str) -> bool:
        keys = _tool_filter_keys(server_name, remote_tool_name, function_name)
        server_rules = self.server_rules or {}
        server_specific_rules = server_rules.get(server_name)
        if server_specific_rules and not keys.intersection(server_specific_rules):
            return False
        return True


def materialize_mcp_server_tools(
    servers: Iterable[McpServerDefinition],
    *,
    tool_filter: McpToolFilter | None = None,
) -> list[McpMaterializedTool]:
    materialized: list[McpMaterializedTool] = []
    used_names: dict[str, str] = {}
    active_filter = tool_filter if isinstance(tool_filter, McpToolFilter) else McpToolFilter()
    for server in servers or []:
        client = McpServerClient(server)
        transport = _transport_name(server.config)
        mark_mcp_starting(server.name, transport=transport)
        try:
            remote_tools = client.list_tools()
            materialized_count = 0
            for remote_tool in remote_tools:
                remote_name = _tool_attr(remote_tool, "name")
                if not remote_name:
                    raise McpServerLoadError(f"MCP server {server.name}: tool without a name")
                function_name = _materialized_function_name(server.name, remote_name)
                if not active_filter.allows(
                    server_name=server.name,
                    remote_tool_name=remote_name,
                    function_name=function_name,
                ):
                    continue
                previous = used_names.get(function_name)
                identity = f"{server.name}:{remote_name}"
                if previous and previous != identity:
                    raise McpServerLoadError(
                        f"MCP tool name collision for {function_name}: {previous} and {identity}"
                    )
                used_names[function_name] = identity
                materialized.append(
                    McpMaterializedTool(
                        server_name=server.name,
                        remote_tool_name=remote_name,
                        function_name=function_name,
                        declaration=_build_tool_declaration(server, remote_tool, function_name),
                        callable=_build_tool_callable(client, server, remote_name, function_name),
                    )
                )
                materialized_count += 1
            mark_mcp_ready(server.name, transport=transport, tool_count=materialized_count)
        except CancellationRequested:
            raise
        except Exception as exc:
            load_error = _as_mcp_server_load_error(server, exc)
            mark_mcp_failed(server.name, f"{type(load_error).__name__}: {load_error}", transport=transport)
            raise load_error from exc
    return materialized


class McpServerClient:
    def __init__(self, server: McpServerDefinition):
        self.server = server

    def list_tools(self) -> list[Any]:
        ttl = _timeout_seconds(self.server.config, "toolListTtlSeconds", DEFAULT_MCP_TOOL_LIST_TTL_SECONDS)
        key = {"name": self.server.name, "config": self.server.config}
        return cached_mcp_tool_list(key, lambda: anyio.run(self._list_tools_async), ttl_seconds=ttl)

    def call_tool(self, tool_name: str, arguments: dict[str, Any]) -> Any:
        return anyio.run(
            self._call_tool_with_cancel_async,
            tool_name,
            arguments,
            current_tool_call_cancel_source(),
        )

    async def _call_tool_with_cancel_async(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        cancel_source: Any,
    ) -> Any:
        if cancel_source is None:
            return await self._call_tool_async(tool_name, arguments)

        result: dict[str, Any] = {}
        cancelled = False

        async with anyio.create_task_group() as task_group:
            async def execute() -> None:
                result["value"] = await self._call_tool_async(tool_name, arguments)
                task_group.cancel_scope.cancel()

            async def watch_cancellation() -> None:
                nonlocal cancelled
                while True:
                    if is_cancel_requested(cancel_source):
                        cancelled = True
                        task_group.cancel_scope.cancel()
                        return
                    await anyio.sleep(0.05)

            task_group.start_soon(execute)
            task_group.start_soon(watch_cancellation)

        if cancelled:
            raise CancellationRequested("Operation cancelled.")
        return result.get("value")

    async def _list_tools_async(self) -> list[Any]:
        async def op(session):
            result = await session.list_tools()
            return list(getattr(result, "tools", []) or [])

        return await self._with_session(op)

    async def _call_tool_async(
        self,
        tool_name: str,
        arguments: dict[str, Any],
    ) -> Any:
        async def progress(value, total, message):
            report_tool_progress({"server": self.server.name, "remote_tool": tool_name,
                                  "progress": value, "total": total, "message": message})

        async def op(session, init_result=None):
            if server_supports_mcp_tasks(init_result) and callable(getattr(session, "send_request", None)):
                raw_result = await send_mcp_task_rpc(
                    session, "tools/call", {"name": tool_name, "arguments": arguments or {}}
                )
                task_handle = extract_mcp_task_handle(raw_result)
                if task_handle is not None:
                    return await follow_mcp_task_async(
                        lambda method, params: send_mcp_task_rpc(session, method, params),
                        task_handle,
                        server_name=self.server.name,
                        tool_name=tool_name,
                        on_progress=report_tool_progress,
                        cancel_source=current_tool_call_cancel_source(),
                    )
                return validate_mcp_tool_result(raw_result)
            return await session.call_tool(tool_name, arguments or {}, progress_callback=progress)

        result = await self._with_session(op, tool_execution=True)
        return normalize_mcp_call_result(result)

    async def _with_session(self, op: Callable[[Any], Any], *, tool_execution: bool = False) -> Any:
        try:
            from mcp import ClientSession
        except ImportError as exc:
            raise McpServerLoadError("Python package `mcp` is required for MCP server support.") from exc

        # The owning ToolTask supplies reporting deadlines without closing the MCP
        # session. Discovery keeps bounded reads; execution can finish at any time.
        read_timeout = None if tool_execution else _read_timeout(self.server.config)
        stream_read_timeout = None if tool_execution else _timeout_seconds(self.server.config, "sseReadTimeout", 300)
        transport = _transport_name(self.server.config)
        if transport == "stdio":
            from mcp.client.stdio import StdioServerParameters, stdio_client

            params = StdioServerParameters(
                command=_required_string(self.server.config, "command", self.server.name),
                args=_string_list(self.server.config.get("args"), "args", self.server.name),
                env=_string_map_optional(self.server.config.get("env"), "env", self.server.name),
                cwd=_optional_string(self.server.config.get("cwd"), "cwd", self.server.name),
            )
            async with stdio_client(params) as (read_stream, write_stream):
                async with ClientSession(read_stream, write_stream, read_timeout_seconds=read_timeout) as session:
                    init_result = await session.initialize()
                    return await _invoke_session_op(op, session, init_result)

        if transport == "sse":
            from mcp.client.sse import sse_client

            async with sse_client(
                _required_string(self.server.config, "url", self.server.name),
                headers=_string_map_optional(self.server.config.get("headers"), "headers", self.server.name),
                timeout=_timeout_seconds(self.server.config, "timeout", 30),
                sse_read_timeout=stream_read_timeout,
            ) as (read_stream, write_stream):
                async with ClientSession(read_stream, write_stream, read_timeout_seconds=read_timeout) as session:
                    init_result = await session.initialize()
                    return await _invoke_session_op(op, session, init_result)

        if transport == "streamable-http":
            from mcp.client.streamable_http import streamablehttp_client

            async with streamablehttp_client(
                _required_string(self.server.config, "url", self.server.name),
                headers=_string_map_optional(self.server.config.get("headers"), "headers", self.server.name),
                timeout=_timeout_seconds(self.server.config, "timeout", 30),
                sse_read_timeout=stream_read_timeout,
            ) as (read_stream, write_stream, _get_session_id):
                async with ClientSession(read_stream, write_stream, read_timeout_seconds=read_timeout) as session:
                    init_result = await session.initialize()
                    return await _invoke_session_op(op, session, init_result)

        raise McpServerLoadError(f"MCP server {self.server.name}: unsupported transport {transport!r}")


def _as_mcp_server_load_error(server: McpServerDefinition, exc: Exception) -> McpServerLoadError:
    if isinstance(exc, McpServerLoadError):
        return exc
    summary = exception_summary(exc)
    detail = f": {summary}" if summary else ""
    return McpServerLoadError(f"MCP server {server.name} failed to load tools{detail}")


def _build_tool_callable(
    client: McpServerClient,
    server: McpServerDefinition,
    remote_tool_name: str,
    function_name: str,
) -> Callable[..., Any]:
    def call_mcp_tool(agent=None, **arguments):
        report_tool_progress({"server": server.name, "remote_tool": remote_tool_name, "state": "waiting_for_server"})
        try:
            result = client.call_tool(remote_tool_name, dict(arguments or {}))
        except CancellationRequested:
            raise
        except Exception as exc:
            return build_error_result(
                "exception", tool_name=function_name, error=exception_summary(exc),
                result={"source": "mcp", "phase": "call_tool", "server": server.name,
                        "remote_tool": remote_tool_name},
            )
        return compact_mcp_tool_result(
            server=server,
            remote_tool_name=remote_tool_name,
            function_name=function_name,
            result=result,
            agent=agent,
        )

    call_mcp_tool.__name__ = function_name
    call_mcp_tool.tool_timeout_seconds = _timeout_seconds(server.config, "readTimeoutSeconds", 5)
    return call_mcp_tool


def _build_tool_declaration(server: McpServerDefinition, remote_tool: Any, function_name: str) -> dict[str, Any]:
    remote_name = _tool_attr(remote_tool, "name")
    description = _tool_attr(remote_tool, "description")
    title = _tool_attr(remote_tool, "title")
    parameters = _tool_attr(remote_tool, "inputSchema") or {"type": "object", "properties": {}}
    if not isinstance(parameters, dict):
        raise McpServerLoadError(f"MCP server {server.name}: tool {remote_name} inputSchema must be an object")
    details = [f"MCP server: {server.name}", f"Remote tool: {remote_name}"]
    if title and title != remote_name:
        details.append(f"Title: {title}")
    if description:
        details.append(str(description))
    return {
        "type": "function",
        "function": {
            "name": function_name,
            "description": "\n".join(details),
            "parameters": parameters,
        },
    }


def _tool_attr(tool: Any, name: str) -> Any:
    if isinstance(tool, dict):
        return tool.get(name)
    return getattr(tool, name, None)


def _materialized_function_name(server_name: str, tool_name: str) -> str:
    return f"mcp__{_safe_function_part(server_name)}__{_safe_function_part(tool_name)}"


def _safe_function_part(value: str) -> str:
    text = re.sub(r"[^A-Za-z0-9_-]+", "_", str(value or "").strip())
    text = re.sub(r"_+", "_", text).strip("_")
    if not text:
        raise McpServerLoadError("MCP server/tool name cannot be converted to a provider-safe function name")
    return text


def _tool_filter_keys(server_name: str, remote_tool_name: str, function_name: str) -> set[str]:
    return {
        str(remote_tool_name or "").strip(),
        str(function_name or "").strip(),
        f"{str(server_name or '').strip()}:{str(remote_tool_name or '').strip()}",
        f"{str(server_name or '').strip()}.{str(remote_tool_name or '').strip()}",
    }


def _transport_name(config: dict[str, Any]) -> str:
    value = config.get("transport")
    if value is None or value == "":
        return "stdio"
    if not isinstance(value, str):
        raise McpServerLoadError("MCP server transport must be a string")
    return value.strip()


def _read_timeout(config: dict[str, Any]) -> timedelta | None:
    value = config.get("readTimeoutSeconds")
    if value in (None, ""):
        return None
    return timedelta(seconds=_positive_float(value, "readTimeoutSeconds"))


def _timeout_seconds(config: dict[str, Any], key: str, default: float) -> float:
    value = config.get(key)
    if value in (None, ""):
        return float(default)
    return _positive_float(value, key)


def _positive_float(value: Any, field: str) -> float:
    try:
        parsed = parse_optional_float_value(f"MCP field {field}", value, minimum_exclusive=0)
    except ValueError as exc:
        raise McpServerLoadError(str(exc)) from exc
    if parsed is None:
        raise McpServerLoadError(f"MCP field {field} must be a positive number")
    return parsed


def _required_string(config: dict[str, Any], field: str, server_name: str) -> str:
    value = _optional_string(config.get(field), field, server_name)
    if not value:
        raise McpServerLoadError(f"MCP server {server_name}: field {field} is required")
    return value


def _optional_string(value: Any, field: str, server_name: str) -> str | None:
    if value in (None, ""):
        return None
    if not isinstance(value, str):
        raise McpServerLoadError(f"MCP server {server_name}: field {field} must be a string")
    return value.strip()


def _string_list(value: Any, field: str, server_name: str) -> list[str]:
    if value in (None, ""):
        return []
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise McpServerLoadError(f"MCP server {server_name}: field {field} must be a string array")
    return [item for item in value]


def _string_map_optional(value: Any, field: str, server_name: str) -> dict[str, str] | None:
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


async def _invoke_session_op(op: Callable[..., Any], session: Any, init_result: Any) -> Any:
    import inspect
    if len(inspect.signature(op).parameters) >= 2:
        return await op(session, init_result)
    return await op(session)
