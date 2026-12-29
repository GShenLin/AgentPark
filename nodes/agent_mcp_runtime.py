from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, Callable, Iterable

import anyio

from nodes.agent_mcp_loader import (
    McpServerDefinition, McpServerLoadError,
    parse_mcp_optional_string as _optional_string,
    parse_mcp_read_timeout as _read_timeout,
    parse_mcp_required_string as _required_string,
    parse_mcp_string_list as _string_list,
    parse_mcp_string_map_optional as _string_map_optional,
    parse_mcp_timeout_seconds as _timeout_seconds,
    parse_mcp_transport_name as _transport_name,
)
from nodes.agent_mcp_results import compact_mcp_tool_result, exception_summary, normalize_mcp_call_result
from src.mcp.lifecycle import mark_mcp_failed, mark_mcp_ready, mark_mcp_starting
from src.mcp.stdio_session_pool import DEFAULT_STDIO_SESSION_IDLE_TIMEOUT_SECONDS, run_pooled_stdio_operation
from src.mcp.mcp_task_input import mcp_task_input_handler_for_agent, sdk_elicitation_callback_for_agent
from src.mcp.mcp_tasks import (
    build_task_call_params, extract_mcp_task_handle, extract_tool_task_support,
    follow_mcp_task_async, inspect_mcp_task_capabilities, send_mcp_task_rpc, validate_mcp_tool_result,
)
from src.mcp.tool_list_cache import DEFAULT_MCP_TOOL_LIST_TTL_SECONDS, cached_mcp_tool_list
from src.runtime_cancellation import CancellationRequested, current_tool_call_cancel_source, is_cancel_requested
from src.tool.tool_execution_result import build_error_result
from src.tool.tool_tasks import report_tool_progress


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
                materialized.append(McpMaterializedTool(
                    server_name=server.name, remote_tool_name=remote_name, function_name=function_name,
                    declaration=_build_tool_declaration(server, remote_tool, function_name),
                    callable=_build_tool_callable(
                        client, server, remote_name, function_name, task_support=extract_tool_task_support(remote_tool)
                    ),
                ))
                materialized_count += 1
            mark_mcp_ready(server.name, transport=transport, tool_count=materialized_count)
        except CancellationRequested:
            raise
        except Exception as exc:
            load_error = _as_mcp_server_load_error(server, exc)
            mark_mcp_failed(server.name, f"{type(load_error).__name__}: {load_error}", transport=transport)
            raise load_error from exc
    return materialized


def _unwrap_exception_group(exc: BaseException) -> BaseException:
    current = exc
    while isinstance(current, BaseExceptionGroup) and len(current.exceptions) == 1:
        current = current.exceptions[0]
    return current


async def _run_cancellable_op(coro_factory: Callable[[], Any], cancel_source: Any) -> Any:
    """Run an operation inside a local cancel scope without cancelling the owning transport/session."""
    if cancel_source is None:
        return await coro_factory()
    if is_cancel_requested(cancel_source):
        raise CancellationRequested("Operation cancelled.")
    result: dict[str, Any] = {}
    error_box: list[BaseException] = []
    cancelled = False
    async with anyio.create_task_group() as task_group:
        async def execute() -> None:
            try:
                result["value"] = await coro_factory()
            except BaseException as exc:
                if not isinstance(exc, anyio.get_cancelled_exc_class()):
                    error_box.append(exc)
            finally:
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
    if error_box:
        raise error_box[0]
    return result.get("value")


class McpServerClient:
    def __init__(self, server: McpServerDefinition):
        self.server = server

    def list_tools(self) -> list[Any]:
        ttl = _timeout_seconds(self.server.config, "toolListTtlSeconds", DEFAULT_MCP_TOOL_LIST_TTL_SECONDS)
        key = {"name": self.server.name, "config": self.server.config}
        return cached_mcp_tool_list(key, lambda: anyio.run(self._list_tools_async), ttl_seconds=ttl)

    def call_tool(self, tool_name: str, arguments: dict[str, Any]) -> Any:
        return self._call_tool_with_context(tool_name, arguments)

    def _call_tool_with_context(
        self, tool_name: str, arguments: dict[str, Any], *, task_support: str = "", agent: Any = None
    ) -> Any:
        return anyio.run(
            lambda: self._call_tool_with_cancel_async(
                tool_name, arguments, current_tool_call_cancel_source(), task_support=task_support, agent=agent
            )
        )

    async def _call_tool_with_cancel_async(
        self, tool_name: str, arguments: dict[str, Any], cancel_source: Any, *, task_support: str = "", agent: Any = None
    ) -> Any:
        if cancel_source is not None and is_cancel_requested(cancel_source):
            raise CancellationRequested("Operation cancelled.")
        return await self._call_tool_async(
            tool_name, arguments, task_support=task_support, agent=agent, cancel_source=cancel_source
        )

    async def _list_tools_async(self) -> list[Any]:
        async def op(session):
            result = await session.list_tools()
            return list(getattr(result, "tools", []) or [])

        return await self._with_session(op)

    async def _call_tool_async(
        self, tool_name: str, arguments: dict[str, Any], *, task_support: str = "", agent: Any = None, cancel_source: Any = None
    ) -> Any:
        active_cancel = cancel_source if cancel_source is not None else current_tool_call_cancel_source()
        sdk_elicitation_cb = sdk_elicitation_callback_for_agent(
            agent, server_name=self.server.name, tool_name=tool_name, cancel_source=active_cancel
        )

        async def progress(value, total, message):
            report_tool_progress({"server": self.server.name, "remote_tool": tool_name,
                                  "progress": value, "total": total, "message": message})

        async def op(session, init_result=None):
            caps = inspect_mcp_task_capabilities(init_result)
            if task_support == "required" and not caps.supports_tool_call:
                raise RuntimeError(
                    f"MCP tool {tool_name!r} requires task execution, but server {self.server.name!r} does not support task-augmented tools/call."
                )
            use_task_rpc = (
                caps.supports_tool_call
                and callable(getattr(session, "send_request", None))
                and (caps.dialect == "mrtr" or (caps.dialect == "sdk" and task_support in {"required", "optional"}))
            )
            if use_task_rpc:
                on_input = (
                    mcp_task_input_handler_for_agent(
                        agent, server_name=self.server.name, tool_name=tool_name, cancel_source=active_cancel
                    )
                    if caps.dialect == "mrtr"
                    else None
                )
                call_params = build_task_call_params(
                    tool_name, arguments, dialect=caps.dialect, task_support=task_support, enable_elicitation=on_input is not None
                )
                raw_result = await _run_cancellable_op(
                    lambda: send_mcp_task_rpc(session, "tools/call", call_params), active_cancel
                )
                task_handle = extract_mcp_task_handle(raw_result, dialect=caps.dialect)
                if task_handle is not None:
                    return await follow_mcp_task_async(
                        lambda method, params: send_mcp_task_rpc(session, method, params),
                        task_handle, server_name=self.server.name, tool_name=tool_name, dialect=caps.dialect,
                        supports_cancel=caps.supports_cancel, sdk_elicitation_enabled=sdk_elicitation_cb is not None,
                        on_progress=report_tool_progress, on_input_required=on_input, cancel_source=active_cancel,
                    )
                return validate_mcp_tool_result(raw_result, dialect=caps.dialect)
            return await _run_cancellable_op(
                lambda: session.call_tool(tool_name, arguments or {}, progress_callback=progress), active_cancel
            )

        session_kwargs: dict[str, Any] = {"tool_execution": True}
        if sdk_elicitation_cb is not None:
            session_kwargs["elicitation_callback"] = sdk_elicitation_cb
        if active_cancel is not None:
            import inspect
            if "cancel_source" in inspect.signature(self._with_session).parameters:
                session_kwargs["cancel_source"] = active_cancel
        try:
            result = await self._with_session(op, **session_kwargs)
        except BaseExceptionGroup as eg:
            raise _unwrap_exception_group(eg) from None
        return normalize_mcp_call_result(result)

    async def _with_session(
        self, op: Callable[..., Any], *, tool_execution: bool = False, elicitation_callback: Any = None, cancel_source: Any = None
    ) -> Any:
        try:
            from mcp import ClientSession
        except ImportError as exc:
            raise McpServerLoadError("Python package `mcp` is required for MCP server support.") from exc

        read_timeout = None if tool_execution else _read_timeout(self.server.config)
        stream_read_timeout = None if tool_execution else _timeout_seconds(self.server.config, "sseReadTimeout", 300)
        session_kwargs: dict[str, Any] = {"read_timeout_seconds": read_timeout}
        if elicitation_callback is not None:
            session_kwargs["elicitation_callback"] = elicitation_callback

        async def run_session(read_stream: Any, write_stream: Any) -> Any:
            async with ClientSession(read_stream, write_stream, **session_kwargs) as session:
                init_result = await _run_cancellable_op(session.initialize, cancel_source)
                return await _invoke_session_op(op, session, init_result)

        transport = _transport_name(self.server.config)
        if transport == "stdio":
            command = _required_string(self.server.config, "command", self.server.name)
            args = _string_list(self.server.config.get("args"), "args", self.server.name)
            env = _string_map_optional(self.server.config.get("env"), "env", self.server.name)
            cwd = _optional_string(self.server.config.get("cwd"), "cwd", self.server.name)
            persistent = self.server.config.get("persistentSession", True)
            if not isinstance(persistent, bool):
                raise McpServerLoadError("MCP field persistentSession must be a boolean")
            if persistent:
                idle_timeout = _timeout_seconds(
                    self.server.config,
                    "sessionIdleTimeoutSeconds",
                    DEFAULT_STDIO_SESSION_IDLE_TIMEOUT_SECONDS,
                )
                return await run_pooled_stdio_operation(
                    server_name=self.server.name,
                    command=command,
                    args=args,
                    cwd=cwd,
                    env=env,
                    op=op,
                    idle_timeout_seconds=idle_timeout,
                    elicitation_callback=elicitation_callback,
                    read_timeout=read_timeout,
                    cancel_source=cancel_source,
                    prefer_any_existing_base=not tool_execution,
                )
            from mcp.client.stdio import StdioServerParameters
            from src.mcp.bounded_stdio_transport import bounded_stdio_client
            params = StdioServerParameters(command=command, args=args, env=env, cwd=cwd)
            async with bounded_stdio_client(params) as (read_stream, write_stream):
                return await run_session(read_stream, write_stream)
        if transport == "sse":
            from mcp.client.sse import sse_client
            async with sse_client(
                _required_string(self.server.config, "url", self.server.name),
                headers=_string_map_optional(self.server.config.get("headers"), "headers", self.server.name),
                timeout=_timeout_seconds(self.server.config, "timeout", 30), sse_read_timeout=stream_read_timeout,
            ) as (read_stream, write_stream):
                return await run_session(read_stream, write_stream)
        if transport == "streamable-http":
            from mcp.client.streamable_http import streamablehttp_client
            async with streamablehttp_client(
                _required_string(self.server.config, "url", self.server.name),
                headers=_string_map_optional(self.server.config.get("headers"), "headers", self.server.name),
                timeout=_timeout_seconds(self.server.config, "timeout", 30), sse_read_timeout=stream_read_timeout,
            ) as (read_stream, write_stream, _get_session_id):
                return await run_session(read_stream, write_stream)
        raise McpServerLoadError(f"MCP server {self.server.name}: unsupported transport {transport!r}")


def _as_mcp_server_load_error(server: McpServerDefinition, exc: Exception) -> McpServerLoadError:
    if isinstance(exc, McpServerLoadError):
        return exc
    summary = exception_summary(exc)
    detail = f": {summary}" if summary else ""
    return McpServerLoadError(f"MCP server {server.name} failed to load tools{detail}")


def _build_tool_callable(
    client: McpServerClient, server: McpServerDefinition, remote_tool_name: str, function_name: str, *, task_support: str = ""
) -> Callable[..., Any]:
    def call_mcp_tool(agent=None, **arguments):
        report_tool_progress({"server": server.name, "remote_tool": remote_tool_name, "state": "waiting_for_server"})
        try:
            args = dict(arguments or {})
            call_ctx = getattr(client, "_call_tool_with_context", None)
            result = call_ctx(remote_tool_name, args, task_support=task_support, agent=agent) if callable(call_ctx) else client.call_tool(remote_tool_name, args)
        except CancellationRequested:
            raise
        except Exception as exc:
            summary = exception_summary(exc)
            mark_mcp_failed(server.name, f"{type(exc).__name__}: {summary}", transport=_transport_name(server.config))
            return build_error_result(
                "exception", tool_name=function_name, error=summary,
                result={"source": "mcp", "phase": "call_tool", "server": server.name, "remote_tool": remote_tool_name},
            )
        return compact_mcp_tool_result(
            server=server, remote_tool_name=remote_tool_name, function_name=function_name, result=result, agent=agent,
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
    return {"type": "function", "function": {"name": function_name, "description": "\n".join(details), "parameters": parameters}}


def _tool_attr(tool: Any, name: str) -> Any:
    return tool.get(name) if isinstance(tool, dict) else getattr(tool, name, None)


def _materialized_function_name(server_name: str, tool_name: str) -> str:
    return f"mcp__{_safe_function_part(server_name)}__{_safe_function_part(tool_name)}"


def _safe_function_part(value: str) -> str:
    text = re.sub(r"[^A-Za-z0-9_-]+", "_", str(value or "").strip())
    text = re.sub(r"_+", "_", text).strip("_")
    if not text:
        raise McpServerLoadError("MCP server/tool name cannot be converted to a provider-safe function name")
    return text


def _tool_filter_keys(server_name: str, remote_tool_name: str, function_name: str) -> set[str]:
    s, r = str(server_name or "").strip(), str(remote_tool_name or "").strip()
    return {r, str(function_name or "").strip(), f"{s}:{r}", f"{s}.{r}"}


async def _invoke_session_op(op: Callable[..., Any], session: Any, init_result: Any) -> Any:
    import inspect
    if len(inspect.signature(op).parameters) >= 2:
        return await op(session, init_result)
    return await op(session)
