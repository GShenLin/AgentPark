"""Standard MCP Tasks protocol client runner (tasks/get, tasks/update, tasks/cancel, tasks/result)."""
from __future__ import annotations

from collections.abc import Awaitable, Callable
import time
from typing import Any

import anyio

from src.mcp.mcp_task_protocol import (
    CLIENT_CAPABILITIES_META_KEY,
    DEFAULT_POLL_INTERVAL_SECONDS,
    DEFAULT_TASK_TTL_MS,
    McpTaskCapabilities,
    McpTaskDialect,
    McpTaskHandle,
    RELATED_TASK_META_KEY,
    TASKS_EXTENSION_ID,
    as_dict,
    build_task_call_params,
    build_task_rpc_params,
    detect_mcp_task_dialect,
    extract_mcp_task_handle,
    extract_tool_task_support,
    inspect_mcp_task_capabilities,
    poll_interval_from_payload,
    server_supports_mcp_tasks,
    validate_mcp_tool_result,
    verify_polled_task_id,
)
from src.runtime_cancellation import CancellationRequested, is_cancel_requested
from src.tool.task_contract import build_external_task_metadata

DEFAULT_TASK_DEADLINE_SECONDS = 600.0
CANCEL_RPC_TIMEOUT_SECONDS = 3.0
MAX_CONSECUTIVE_POLL_FAILURES = 3

_INPUT_STATES = frozenset({"input_required", "inputRequired", "waiting_for_input", "waitingForInput"})
_COMPLETED_STATES = frozenset({"completed", "succeeded", "done"})
_FAILED_STATES = frozenset({"failed", "error"})
_CANCELLED_STATES = frozenset({"cancelled", "canceled"})
_PERMANENT_JSONRPC_CODES = frozenset({-32700, -32600, -32601, -32602, -32603})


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
    *,
    dialect: str = "auto",
    enable_elicitation: bool = False,
) -> str:
    try:
        with anyio.CancelScope(shield=True):
            with anyio.fail_after(CANCEL_RPC_TIMEOUT_SECONDS):
                params = build_task_rpc_params(
                    {"taskId": task_id}, dialect=dialect, enable_elicitation=enable_elicitation
                )
                await rpc_call("tasks/cancel", params)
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
        return as_dict(await rpc_call(method, params))


async def follow_mcp_task_async(
    rpc_call: Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]],
    handle: McpTaskHandle,
    *,
    server_name: str,
    tool_name: str,
    dialect: str = "auto",
    supports_cancel: bool = True,
    sdk_elicitation_enabled: bool = False,
    on_progress: Callable[[dict[str, Any]], None] | None = None,
    on_input_required: Callable[[dict[str, Any]], Awaitable[dict[str, Any]]] | None = None,
    cancel_source: object = None,
    deadline_seconds: float = DEFAULT_TASK_DEADLINE_SECONDS,
) -> dict[str, Any]:
    """Follow an accepted MCP task with live-session cancellation, dialect separation, and strict result validation."""
    deadline = time.monotonic() + max(0.05, float(deadline_seconds))
    poll_interval = handle.poll_interval_seconds
    state_version = 1
    last_status = handle.status
    last_message = handle.message or "Working"
    consecutive_errors = 0
    answered_input_ids: set[str] = set()
    cancel_sent = False
    enable_elicitation = on_input_required is not None

    def rpc_params(base: dict[str, Any]) -> dict[str, Any]:
        return build_task_rpc_params(base, dialect=dialect, enable_elicitation=enable_elicitation)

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
        on_progress({
            "server": server_name, "remote_tool": tool_name, "task_id": handle.task_id,
            "status": status, "message": message, "task_contract": contract.to_dict(),
        })

    async def send_cancel_once() -> str:
        nonlocal cancel_sent
        if cancel_sent or not supports_cancel:
            return ""
        cancel_sent = True
        return await _cancel_task_best_effort(
            rpc_call, handle.task_id, dialect=dialect, enable_elicitation=enable_elicitation
        )

    emit("running", last_message)

    async def _poll_loop() -> dict[str, Any]:
        nonlocal poll_interval, state_version, last_status, last_message, consecutive_errors, cancel_sent
        while True:
            if is_cancel_requested(cancel_source):
                raise CancellationRequested(f"MCP task {handle.task_id} cancelled.")

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"MCP task {handle.task_id} timed out after {deadline_seconds:.2f}s.")

            if await _sleep_cancellable(min(poll_interval, remaining), cancel_source):
                raise CancellationRequested(f"MCP task {handle.task_id} cancelled.")

            try:
                polled = await _call_bounded(rpc_call, "tasks/get", rpc_params({"taskId": handle.task_id}), deadline)
                verify_polled_task_id(polled, handle.task_id)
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
            poll_interval = poll_interval_from_payload(polled)
            state_version += 1

            if status in _COMPLETED_STATES:
                if dialect == "mrtr":
                    if "result" not in polled or not isinstance(polled["result"], dict):
                        raise ValueError("Malformed MRTR completed task: missing object 'result' field.")
                    return validate_mcp_tool_result(
                        polled["result"], from_task_completed=True, dialect="mrtr", expected_task_id=handle.task_id
                    )
                if dialect == "sdk":
                    fetched = await _call_bounded(rpc_call, "tasks/result", {"taskId": handle.task_id}, deadline)
                    return validate_mcp_tool_result(
                        fetched, from_task_completed=True, dialect="sdk", expected_task_id=handle.task_id
                    )
                if "result" in polled:
                    return validate_mcp_tool_result(
                        polled["result"], from_task_completed=True, dialect=dialect, expected_task_id=handle.task_id
                    )
                if "content" in polled or "structuredContent" in polled or "isError" in polled:
                    return validate_mcp_tool_result(
                        polled, from_task_completed=True, dialect=dialect, expected_task_id=handle.task_id
                    )
                fetched = await _call_bounded(rpc_call, "tasks/result", rpc_params({"taskId": handle.task_id}), deadline)
                return validate_mcp_tool_result(
                    fetched, from_task_completed=True, dialect=dialect, expected_task_id=handle.task_id
                )

            if status in _FAILED_STATES:
                error_msg = message or str(polled.get("error") or "MCP task failed.")
                return {"isError": True, "content": [{"type": "text", "text": error_msg}]}

            if status in _CANCELLED_STATES:
                cancel_sent = True
                raise CancellationRequested(message or f"MCP task {handle.task_id} was cancelled by server.")

            if status in _INPUT_STATES:
                display = message or "Waiting for input"
                if status != last_status or display != last_message:
                    last_status, last_message = status, display
                    emit("input_required", display)

                # SDK 1.28 dialect: `tasks/result` drives server->client `elicitation/create` on ClientSession.
                if dialect == "sdk":
                    if not sdk_elicitation_enabled:
                        cancel_err = await send_cancel_once()
                        extra = f" (cancel error: {cancel_err})" if cancel_err else ""
                        return {
                            "isError": True,
                            "content": [{"type": "text", "text": f"MCP SDK task {handle.task_id} requested input ({display}), but no elicitation callback is configured.{extra}"}],
                        }
                    fetched = await _call_bounded(rpc_call, "tasks/result", {"taskId": handle.task_id}, deadline)
                    return validate_mcp_tool_result(
                        fetched, from_task_completed=True, dialect="sdk", expected_task_id=handle.task_id
                    )

                raw_reqs = polled.get("inputRequests")
                if dialect == "mrtr" and (not isinstance(raw_reqs, dict) or not raw_reqs):
                    raise ValueError("Malformed MRTR input_required: inputRequests must be a non-empty object.")
                if isinstance(raw_reqs, dict):
                    if not raw_reqs:
                        raise ValueError("Malformed MCP input_required: inputRequests cannot be empty.")
                    pending_reqs = {k: v for k, v in raw_reqs.items() if k not in answered_input_ids}
                    if not pending_reqs:
                        continue
                else:
                    pending_reqs = None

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
                    await _call_bounded(
                        rpc_call, "tasks/update", rpc_params({"taskId": handle.task_id, "inputResponses": responses}), deadline
                    )
                    answered_input_ids.update(responses.keys())
                else:
                    await _call_bounded(
                        rpc_call, "tasks/update", rpc_params({"taskId": handle.task_id, **(update_payload or {})}), deadline
                    )
                continue

            display = message or (last_message if status == last_status else "Working")
            if status != last_status or display != last_message:
                last_status, last_message = status, display
                emit("running", display)

    # Run poll loop inside a local cancel scope so cancel_source interrupts in-flight RPCs
    # WITHOUT cancelling the outer ClientSession/transport — ensuring `tasks/cancel` is delivered over the live pipe!
    result_box: dict[str, Any] = {}
    error_box: list[BaseException] = []
    cancelled_by_watcher = False
    try:
        if cancel_source is None:
            return await _poll_loop()
        async with anyio.create_task_group() as tg:
            async def run_loop() -> None:
                try:
                    result_box["value"] = await _poll_loop()
                except BaseException as exc:
                    if not isinstance(exc, anyio.get_cancelled_exc_class()):
                        error_box.append(exc)
                finally:
                    tg.cancel_scope.cancel()

            async def watch_cancel() -> None:
                nonlocal cancelled_by_watcher
                while True:
                    if is_cancel_requested(cancel_source):
                        cancelled_by_watcher = True
                        tg.cancel_scope.cancel()
                        return
                    await anyio.sleep(0.05)

            tg.start_soon(run_loop)
            tg.start_soon(watch_cancel)
        if cancelled_by_watcher:
            raise CancellationRequested(f"MCP task {handle.task_id} cancelled.")
        if error_box:
            raise error_box[0]
        return result_box["value"]
    except CancellationRequested:
        cancel_err = await send_cancel_once()
        if cancel_err:
            emit("cancelled", f"Cancel RPC failed: {cancel_err}", cancel_reason=cancel_err)
        raise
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
    """Send a typed MCP request (MRTR/SDK `tools/call` or `tasks/*`) through `mcp.ClientSession.send_request`."""
    import mcp.types as mcp_types

    class _TaskRpcRequest(mcp_types.Request):
        method: str
        params: dict[str, Any] | None = None

    class _TaskRpcResult(mcp_types.Result):
        pass

    result = await session.send_request(_TaskRpcRequest(method=method, params=params), _TaskRpcResult)
    return as_dict(result)


__all__ = [
    "CLIENT_CAPABILITIES_META_KEY", "DEFAULT_POLL_INTERVAL_SECONDS", "DEFAULT_TASK_TTL_MS",
    "McpTaskCapabilities", "McpTaskDialect", "McpTaskHandle", "RELATED_TASK_META_KEY", "TASKS_EXTENSION_ID",
    "build_task_call_params", "build_task_rpc_params", "detect_mcp_task_dialect",
    "extract_mcp_task_handle", "extract_tool_task_support", "follow_mcp_task_async",
    "inspect_mcp_task_capabilities", "send_mcp_task_rpc", "server_supports_mcp_tasks", "validate_mcp_tool_result",
]
