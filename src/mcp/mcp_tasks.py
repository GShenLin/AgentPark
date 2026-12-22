"""Standard MCP Tasks protocol client runner (tasks/get, tasks/update, tasks/cancel, tasks/result)."""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
import time
from typing import Any

import anyio

from src.runtime_cancellation import CancellationRequested, is_cancel_requested
from src.tool.task_contract import build_external_task_metadata

DEFAULT_POLL_INTERVAL_SECONDS = 0.5
MIN_POLL_INTERVAL_SECONDS = 0.05
MAX_POLL_INTERVAL_SECONDS = 10.0
DEFAULT_TASK_DEADLINE_SECONDS = 600.0
CANCEL_RPC_TIMEOUT_SECONDS = 3.0
MAX_CONSECUTIVE_POLL_FAILURES = 3
TASKS_EXTENSION_ID = "io.modelcontextprotocol/tasks"

_INPUT_STATES = frozenset({"input_required", "inputRequired", "waiting_for_input", "waitingForInput"})
_COMPLETED_STATES = frozenset({"completed", "succeeded", "done"})
_FAILED_STATES = frozenset({"failed", "error"})
_CANCELLED_STATES = frozenset({"cancelled", "canceled"})
_PERMANENT_JSONRPC_CODES = frozenset({-32700, -32600, -32601, -32602, -32603})
_ALLOWED_TOOL_RESULT_KEYS = frozenset({"content", "structuredContent", "isError", "_meta", "meta", "resultType"})


@dataclass(frozen=True)
class McpTaskHandle:
    task_id: str
    status: str
    poll_interval_seconds: float
    message: str = ""


def _as_dict(value: object) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    dump = getattr(value, "model_dump", None)
    if callable(dump):
        dumped = dump(by_alias=True, exclude_none=True)
        if isinstance(dumped, dict):
            return dumped
    return {}


def _require_opaque_task_id(container: dict[str, Any], *, context: str) -> str:
    """Require an exact non-empty string `taskId`; preserve opaque whitespace and forbid coercion/aliases."""
    raw = container.get("taskId")
    if type(raw) is not str or not raw:
        raise ValueError(f"Malformed MCP task {context}: taskId must be a non-empty string.")
    return raw


def server_supports_mcp_tasks(init_result: object) -> bool:
    """Check whether negotiated MCP server capabilities advertise tasks support."""
    data = _as_dict(init_result)
    caps = data.get("capabilities")
    if not isinstance(caps, dict):
        return False
    if isinstance(caps.get("tasks"), dict):
        return True
    extensions = caps.get("extensions")
    if isinstance(extensions, dict) and TASKS_EXTENSION_ID in extensions:
        return True
    experimental = caps.get("experimental")
    if isinstance(experimental, dict) and ("tasks" in experimental or TASKS_EXTENSION_ID in experimental):
        return True
    return False


def validate_mcp_tool_result(payload: object, *, from_task_completed: bool = False) -> dict[str, Any]:
    """Validate a terminal MCP tool result; normalize valid upstream empty receipts and reject malformed shapes."""
    if not isinstance(payload, dict):
        payload = _as_dict(payload)
    if not isinstance(payload, dict):
        raise ValueError("Malformed MCP tool result: expected a JSON object.")
    data = dict(payload)

    raw_result_type = data.get("resultType")
    if raw_result_type is not None:
        if type(raw_result_type) is not str or raw_result_type != "complete":
            raise ValueError(f"Malformed MCP tool result: unsupported resultType {raw_result_type!r}.")

    # Upstream rmcp-client/src/tool_task.rs:378-386 valid empty receipt normalization
    # (only when all present keys are valid MCP tool result keys).
    unknown_keys = set(data) - _ALLOWED_TOOL_RESULT_KEYS
    if from_task_completed and not unknown_keys and data.get("content") is None:
        if (
            len(data) == 0
            or isinstance(data.get("_meta"), dict)
            or (len(data) == 1 and data.get("resultType") == "complete")
        ):
            data["content"] = []

    if unknown_keys and not (
        isinstance(data.get("content"), list)
        or data.get("structuredContent") is not None
        or isinstance(data.get("isError"), bool)
    ):
        raise ValueError(f"Malformed MCP tool result: unrecognized keys {sorted(unknown_keys)}.")

    if "content" in data:
        content = data["content"]
        if not isinstance(content, list):
            raise ValueError("Malformed MCP tool result: content must be a list.")
        for item in content:
            if not isinstance(item, dict) or not isinstance(item.get("type"), str) or not item["type"]:
                raise ValueError("Malformed MCP tool result: each content item must be an object with a non-empty type.")

    if "isError" in data and type(data["isError"]) is not bool:
        raise ValueError("Malformed MCP tool result: isError must be a boolean.")

    has_tool_fields = (
        isinstance(data.get("content"), list)
        or data.get("structuredContent") is not None
        or type(data.get("isError")) is bool
    )
    if not has_tool_fields:
        raise ValueError("Malformed MCP tool result: missing content, structuredContent, or isError.")
    return data


def extract_mcp_task_handle(raw_result: object) -> McpTaskHandle | None:
    """Detect an async task handle (MRTR or nested). Strictly requires non-empty string `taskId`."""
    data = _as_dict(raw_result)
    if not data:
        return None
    raw_result_type = data.get("resultType")
    if isinstance(raw_result_type, str) and raw_result_type.strip().lower() == "task":
        task_id = _require_opaque_task_id(data, context="handle (resultType='task')")
        return McpTaskHandle(
            task_id=task_id,
            status=str(data.get("status") or "working").strip() or "working",
            poll_interval_seconds=_poll_interval(data),
            message=str(data.get("statusMessage") or data.get("message") or "").strip(),
        )
    if "task" in data and data["task"] is not None:
        task_obj = data["task"]
        if not isinstance(task_obj, dict):
            raise ValueError("Malformed MCP task handle: task field must be an object.")
        task_id = _require_opaque_task_id(task_obj, context="handle (nested task)")
        return McpTaskHandle(
            task_id=task_id,
            status=str(task_obj.get("status") or "working").strip() or "working",
            poll_interval_seconds=_poll_interval(task_obj),
            message=str(task_obj.get("statusMessage") or task_obj.get("message") or "").strip(),
        )
    return None


def _poll_interval(obj: dict[str, Any]) -> float:
    raw_ms = obj.get("pollIntervalMs") or obj.get("pollInterval") or obj.get("retryAfterMs")
    if isinstance(raw_ms, (int, float)) and not isinstance(raw_ms, bool) and raw_ms > 0:
        return max(MIN_POLL_INTERVAL_SECONDS, min(MAX_POLL_INTERVAL_SECONDS, float(raw_ms) / 1000.0))
    return DEFAULT_POLL_INTERVAL_SECONDS


def _is_permanent_error(exc: BaseException) -> bool:
    if isinstance(exc, (ValueError, TypeError, KeyError)):
        return True
    error_obj = getattr(exc, "error", None)
    code = getattr(error_obj, "code", None)
    if code is None and isinstance(error_obj, dict):
        code = error_obj.get("code")
    if code is None:
        code = getattr(exc, "code", None)
    return isinstance(code, int) and code in _PERMANENT_JSONRPC_CODES


async def _sleep_cancellable(seconds: float, cancel_source: object) -> bool:
    end = time.monotonic() + max(0.0, seconds)
    while True:
        if is_cancel_requested(cancel_source):
            return True
        remaining = end - time.monotonic()
        if remaining <= 0:
            return False
        await anyio.sleep(min(0.05, remaining))


async def _cancel_task_best_effort(
    rpc_call: Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]],
    task_id: str,
) -> str:
    try:
        with anyio.CancelScope(shield=True):
            with anyio.fail_after(CANCEL_RPC_TIMEOUT_SECONDS):
                await rpc_call("tasks/cancel", {"taskId": task_id})
        return ""
    except BaseException as exc:
        return f"{type(exc).__name__}: {exc}"


async def _call_bounded(
    rpc_call: Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]],
    method: str,
    params: dict[str, Any],
    deadline: float,
) -> dict[str, Any]:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError(f"MCP {method} deadline exceeded.")
    with anyio.fail_after(remaining):
        return _as_dict(await rpc_call(method, params))


def _verify_polled_task_id(polled: dict[str, Any], expected_task_id: str) -> None:
    """Require exact opaque `taskId` echo on every `tasks/get` response (no strip, no alias, no omission)."""
    container = polled["task"] if isinstance(polled.get("task"), dict) and "taskId" not in polled else polled
    returned = container.get("taskId")
    if type(returned) is not str or returned != expected_task_id:
        raise ValueError(
            f"MCP tasks/get returned invalid/mismatched taskId {returned!r}, expected {expected_task_id!r}."
        )


async def follow_mcp_task_async(
    rpc_call: Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]],
    handle: McpTaskHandle,
    *,
    server_name: str,
    tool_name: str,
    on_progress: Callable[[dict[str, Any]], None] | None = None,
    on_input_required: Callable[[dict[str, Any]], Awaitable[dict[str, Any]]] | None = None,
    cancel_source: object = None,
    deadline_seconds: float = DEFAULT_TASK_DEADLINE_SECONDS,
) -> dict[str, Any]:
    """Follow an accepted MCP task with exact opaque taskId matching, strict result validation, and bounded cancellation."""
    deadline = time.monotonic() + max(0.05, float(deadline_seconds))
    poll_interval = handle.poll_interval_seconds
    state_version = 1
    last_status = handle.status
    last_message = handle.message or "Working"
    consecutive_errors = 0
    answered_input_ids: set[str] = set()
    cancel_sent = False

    def emit(status: str, message: str, *, cancel_reason: str = "") -> None:
        if not callable(on_progress):
            return
        contract = build_external_task_metadata(
            internal_task_id=f"mcp:{server_name}:{handle.task_id}",
            external_task_id=handle.task_id,
            tool_name=tool_name,
            backend="mcp_task",
            status=status,
            state_version=state_version,
            recoverable_across_restart=False,
            cancel_reason=cancel_reason,
        )
        on_progress(
            {
                "server": server_name,
                "remote_tool": tool_name,
                "task_id": handle.task_id,
                "status": status,
                "message": message,
                "task_contract": contract.to_dict(),
            }
        )

    async def send_cancel_once() -> str:
        nonlocal cancel_sent
        if cancel_sent:
            return ""
        cancel_sent = True
        return await _cancel_task_best_effort(rpc_call, handle.task_id)

    emit("running", last_message)

    try:
        while True:
            if is_cancel_requested(cancel_source):
                cancel_err = await send_cancel_once()
                if cancel_err:
                    emit("cancelled", f"Cancel RPC failed: {cancel_err}", cancel_reason=cancel_err)
                raise CancellationRequested(f"MCP task {handle.task_id} cancelled.")

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"MCP task {handle.task_id} timed out after {deadline_seconds:.2f}s.")

            if await _sleep_cancellable(min(poll_interval, remaining), cancel_source):
                cancel_err = await send_cancel_once()
                if cancel_err:
                    emit("cancelled", f"Cancel RPC failed: {cancel_err}", cancel_reason=cancel_err)
                raise CancellationRequested(f"MCP task {handle.task_id} cancelled.")

            try:
                polled = await _call_bounded(rpc_call, "tasks/get", {"taskId": handle.task_id}, deadline)
                _verify_polled_task_id(polled, handle.task_id)
                consecutive_errors = 0
            except (CancellationRequested, TimeoutError):
                raise
            except Exception as exc:
                if _is_permanent_error(exc):
                    raise RuntimeError(f"MCP tasks/get permanent error for {handle.task_id}: {exc}") from exc
                consecutive_errors += 1
                if consecutive_errors >= MAX_CONSECUTIVE_POLL_FAILURES or time.monotonic() >= deadline:
                    raise RuntimeError(f"MCP tasks/get failed for {handle.task_id}: {exc}") from exc
                continue

            status = str(polled.get("status") or last_status).strip() or "working"
            message = str(polled.get("statusMessage") or polled.get("message") or "").strip()
            poll_interval = _poll_interval(polled)
            state_version += 1

            if status in _COMPLETED_STATES:
                if "result" in polled:
                    return validate_mcp_tool_result(polled["result"], from_task_completed=True)
                if "content" in polled or "structuredContent" in polled or "isError" in polled:
                    return validate_mcp_tool_result(polled, from_task_completed=True)
                fetched = await _call_bounded(rpc_call, "tasks/result", {"taskId": handle.task_id}, deadline)
                return validate_mcp_tool_result(fetched, from_task_completed=True)

            if status in _FAILED_STATES:
                error_msg = message or str(polled.get("error") or "MCP task failed.")
                return {"isError": True, "content": [{"type": "text", "text": error_msg}]}

            if status in _CANCELLED_STATES:
                raise CancellationRequested(message or f"MCP task {handle.task_id} was cancelled by server.")

            if status in _INPUT_STATES:
                display = message or "Waiting for input"
                raw_reqs = polled.get("inputRequests")
                if isinstance(raw_reqs, dict):
                    pending_reqs = {k: v for k, v in raw_reqs.items() if k not in answered_input_ids}
                    if not pending_reqs:
                        continue
                else:
                    pending_reqs = None

                if status != last_status or display != last_message:
                    last_status, last_message = status, display
                    emit("input_required", display)
                if on_input_required is None:
                    cancel_err = await send_cancel_once()
                    extra = f" (cancel error: {cancel_err})" if cancel_err else ""
                    return {
                        "isError": True,
                        "content": [{"type": "text", "text": f"MCP task {handle.task_id} requested input ({display}), but no input handler is configured.{extra}"}],
                    }
                prompt_payload = {**polled, "inputRequests": pending_reqs} if pending_reqs is not None else polled
                input_remaining = deadline - time.monotonic()
                if input_remaining <= 0:
                    raise TimeoutError(f"MCP task {handle.task_id} timed out before input handling.")
                with anyio.fail_after(input_remaining):
                    update_payload = await on_input_required(prompt_payload)
                if pending_reqs is not None:
                    responses = update_payload.get("inputResponses") if isinstance(update_payload, dict) else None
                    if not isinstance(responses, dict):
                        responses = dict(update_payload or {}) if isinstance(update_payload, dict) else {}
                    await _call_bounded(rpc_call, "tasks/update", {"taskId": handle.task_id, "inputResponses": responses}, deadline)
                    answered_input_ids.update(responses.keys())
                else:
                    await _call_bounded(rpc_call, "tasks/update", {"taskId": handle.task_id, **(update_payload or {})}, deadline)
                continue

            display = message or (last_message if status == last_status else "Working")
            if status != last_status or display != last_message:
                last_status, last_message = status, display
                emit("running", display)
    except TimeoutError as exc:
        cancel_err = await send_cancel_once()
        suffix = f" (cancel error: {cancel_err})" if cancel_err else ""
        raise TimeoutError(f"MCP task {handle.task_id} timed out after {deadline_seconds:.2f}s{suffix}.") from exc
    except anyio.get_cancelled_exc_class():
        cancel_err = await send_cancel_once()
        if cancel_err:
            emit("cancelled", f"Cancel RPC failed on scope cancel: {cancel_err}", cancel_reason=cancel_err)
        raise


async def send_mcp_task_rpc(session: Any, method: str, params: dict[str, Any]) -> dict[str, Any]:
    """Send a typed MCP request (MRTR `tools/call` or `tasks/*`) through `mcp.ClientSession.send_request`."""
    import mcp.types as mcp_types

    class _TaskRpcRequest(mcp_types.Request):
        method: str
        params: dict[str, Any] | None = None

    class _TaskRpcResult(mcp_types.Result):
        pass

    result = await session.send_request(_TaskRpcRequest(method=method, params=params), _TaskRpcResult)
    return _as_dict(result)


__all__ = [
    "DEFAULT_POLL_INTERVAL_SECONDS", "McpTaskHandle", "TASKS_EXTENSION_ID",
    "extract_mcp_task_handle", "follow_mcp_task_async", "send_mcp_task_rpc",
    "server_supports_mcp_tasks", "validate_mcp_tool_result",
]
