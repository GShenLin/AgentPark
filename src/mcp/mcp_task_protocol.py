"""MCP Tasks protocol dialect/capability negotiation, parameter builders, and strict payload validation."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

DEFAULT_POLL_INTERVAL_SECONDS = 0.5
MIN_POLL_INTERVAL_SECONDS = 0.05
MAX_POLL_INTERVAL_SECONDS = 10.0
DEFAULT_TASK_TTL_MS = 60_000
TASKS_EXTENSION_ID = "io.modelcontextprotocol/tasks"
CLIENT_CAPABILITIES_META_KEY = "io.modelcontextprotocol/clientCapabilities"
RELATED_TASK_META_KEY = "io.modelcontextprotocol/related-task"

McpTaskDialect = Literal["mrtr", "sdk", "none"]

_ALLOWED_TOOL_RESULT_KEYS = frozenset({"content", "structuredContent", "isError", "_meta", "meta", "resultType"})
_VALID_TASK_SUPPORTS = frozenset({"required", "optional", "forbidden"})


@dataclass(frozen=True)
class McpTaskCapabilities:
    dialect: McpTaskDialect
    supports_tool_call: bool
    supports_cancel: bool


@dataclass(frozen=True)
class McpTaskHandle:
    task_id: str
    status: str
    poll_interval_seconds: float
    message: str = ""


def as_dict(value: object) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    dump = getattr(value, "model_dump", None)
    if callable(dump):
        dumped = dump(by_alias=True, exclude_none=True)
        if isinstance(dumped, dict):
            return dumped
    return {}


def inspect_mcp_task_capabilities(init_result: object) -> McpTaskCapabilities:
    """Inspect negotiated MCP server task capabilities and sub-capabilities (`requests.tools.call`, `cancel`)."""
    data = as_dict(init_result)
    caps = data.get("capabilities")
    if not isinstance(caps, dict):
        return McpTaskCapabilities("none", False, False)
    extensions = caps.get("extensions")
    if isinstance(extensions, dict) and TASKS_EXTENSION_ID in extensions:
        return McpTaskCapabilities("mrtr", True, True)
    experimental = caps.get("experimental")
    if isinstance(experimental, dict) and TASKS_EXTENSION_ID in experimental:
        return McpTaskCapabilities("mrtr", True, True)

    tasks_cap = caps.get("tasks") if isinstance(caps.get("tasks"), dict) else None
    if tasks_cap is None and isinstance(experimental, dict) and isinstance(experimental.get("tasks"), dict):
        tasks_cap = experimental.get("tasks")
    if isinstance(tasks_cap, dict):
        requests = tasks_cap.get("requests")
        tools_req = requests.get("tools") if isinstance(requests, dict) else None
        supports_tool_call = isinstance(tools_req, dict) and isinstance(tools_req.get("call"), dict)
        supports_cancel = isinstance(tasks_cap.get("cancel"), dict)
        return McpTaskCapabilities("sdk", supports_tool_call, supports_cancel)
    return McpTaskCapabilities("none", False, False)


def detect_mcp_task_dialect(init_result: object) -> McpTaskDialect:
    return inspect_mcp_task_capabilities(init_result).dialect


def server_supports_mcp_tasks(init_result: object) -> bool:
    """Return True only when the server actually advertises task-augmented `tools/call` support."""
    return inspect_mcp_task_capabilities(init_result).supports_tool_call


def extract_tool_task_support(remote_tool: object) -> str:
    """Extract MCP SDK Tool.execution.taskSupport ('required' | 'optional' | 'forbidden' | '')."""
    execution = remote_tool.get("execution") if isinstance(remote_tool, dict) else getattr(remote_tool, "execution", None)
    if execution is None:
        return ""
    raw = execution.get("taskSupport") if isinstance(execution, dict) else getattr(execution, "taskSupport", None)
    value = str(raw or "").strip().lower()
    return value if value in _VALID_TASK_SUPPORTS else ""


def build_mrtr_client_capabilities_meta(*, enable_elicitation: bool = False) -> dict[str, Any]:
    caps: dict[str, Any] = {"extensions": {TASKS_EXTENSION_ID: {}}}
    if enable_elicitation:
        caps["elicitation"] = {}
    return {CLIENT_CAPABILITIES_META_KEY: caps}


def build_task_call_params(
    tool_name: str,
    arguments: dict[str, Any] | None,
    *,
    dialect: McpTaskDialect,
    task_support: str = "",
    enable_elicitation: bool = False,
    task_ttl_ms: int = DEFAULT_TASK_TTL_MS,
) -> dict[str, Any]:
    """Construct dialect-accurate `tools/call` params for MRTR or SDK task-augmented execution."""
    params: dict[str, Any] = {"name": tool_name, "arguments": dict(arguments or {})}
    if dialect == "mrtr":
        params["_meta"] = build_mrtr_client_capabilities_meta(enable_elicitation=enable_elicitation)
    elif dialect == "sdk" and task_support in {"required", "optional"}:
        params["task"] = {"ttl": max(1_000, int(task_ttl_ms))}
    return params


def build_task_rpc_params(
    base_params: dict[str, Any],
    *,
    dialect: str = "auto",
    enable_elicitation: bool = False,
) -> dict[str, Any]:
    """Attach MRTR `_meta.io.modelcontextprotocol/clientCapabilities` on `tasks/*` RPCs when in MRTR mode."""
    params = dict(base_params)
    if dialect == "mrtr":
        existing_meta = dict(params.get("_meta")) if isinstance(params.get("_meta"), dict) else {}
        existing_meta.update(build_mrtr_client_capabilities_meta(enable_elicitation=enable_elicitation))
        params["_meta"] = existing_meta
    return params


def poll_interval_from_payload(obj: dict[str, Any]) -> float:
    raw_ms = obj.get("pollIntervalMs") or obj.get("pollInterval") or obj.get("retryAfterMs")
    if isinstance(raw_ms, (int, float)) and not isinstance(raw_ms, bool) and raw_ms > 0:
        return max(MIN_POLL_INTERVAL_SECONDS, min(MAX_POLL_INTERVAL_SECONDS, float(raw_ms) / 1000.0))
    return DEFAULT_POLL_INTERVAL_SECONDS


def require_opaque_task_id(container: dict[str, Any], *, context: str) -> str:
    """Require an exact non-empty string `taskId`; preserve opaque whitespace and forbid coercion/aliases."""
    raw = container.get("taskId")
    if type(raw) is not str or not raw:
        raise ValueError(f"Malformed MCP task {context}: taskId must be a non-empty string.")
    return raw


def verify_polled_task_id(polled: dict[str, Any], expected_task_id: str) -> None:
    """Require exact opaque `taskId` echo on every `tasks/get` response (no strip, no alias, no omission)."""
    container = polled["task"] if isinstance(polled.get("task"), dict) and "taskId" not in polled else polled
    returned = container.get("taskId")
    if type(returned) is not str or returned != expected_task_id:
        raise ValueError(
            f"MCP tasks/get returned invalid/mismatched taskId {returned!r}, expected {expected_task_id!r}."
        )


def extract_mcp_task_handle(raw_result: object, *, dialect: str = "auto") -> McpTaskHandle | None:
    """Detect an async task handle (MRTR or SDK nested). Strictly requires non-empty string `taskId`."""
    data = as_dict(raw_result)
    if not data:
        return None
    raw_result_type = data.get("resultType")
    if dialect in {"auto", "mrtr"} and isinstance(raw_result_type, str) and raw_result_type.strip().lower() == "task":
        task_id = require_opaque_task_id(data, context="handle (resultType='task')")
        return McpTaskHandle(
            task_id=task_id,
            status=str(data.get("status") or "working").strip() or "working",
            poll_interval_seconds=poll_interval_from_payload(data),
            message=str(data.get("statusMessage") or data.get("message") or "").strip(),
        )
    if dialect in {"auto", "sdk"} and "task" in data and data["task"] is not None:
        task_obj = data["task"]
        if not isinstance(task_obj, dict):
            raise ValueError("Malformed MCP task handle: task field must be an object.")
        task_id = require_opaque_task_id(task_obj, context="handle (nested task)")
        return McpTaskHandle(
            task_id=task_id,
            status=str(task_obj.get("status") or "working").strip() or "working",
            poll_interval_seconds=poll_interval_from_payload(task_obj),
            message=str(task_obj.get("statusMessage") or task_obj.get("message") or "").strip(),
        )
    return None


def _validate_content_block(item: object) -> None:
    if not isinstance(item, dict):
        raise ValueError("Malformed MCP tool result: each content item must be an object.")
    item_type = item.get("type")
    if type(item_type) is not str or not item_type:
        raise ValueError("Malformed MCP tool result: each content item must have a non-empty string type.")
    if item_type == "text" and type(item.get("text")) is not str:
        raise ValueError("Malformed MCP tool result: text content block must have a string 'text' field.")
    if item_type in {"image", "audio"}:
        if type(item.get("data")) is not str or type(item.get("mimeType")) is not str:
            raise ValueError(f"Malformed MCP tool result: {item_type} content block requires string data and mimeType.")
    if item_type == "resource" and not isinstance(item.get("resource"), dict):
        raise ValueError("Malformed MCP tool result: resource content block requires a 'resource' object.")


def _validate_with_sdk_call_tool_result(data: dict[str, Any]) -> None:
    """Validate normalized tool result against `mcp.types.CallToolResult` strict schema."""
    import mcp.types as mcp_types

    candidate = {k: v for k, v in data.items() if k != "resultType"}
    try:
        mcp_types.CallToolResult.model_validate(candidate)
    except Exception as exc:
        raise ValueError(f"Malformed MCP tool result (CallToolResult contract): {exc}") from exc


def validate_mcp_tool_result(
    payload: object,
    *,
    from_task_completed: bool = False,
    dialect: str = "auto",
    expected_task_id: str = "",
) -> dict[str, Any]:
    """Strictly validate a terminal MCP tool result; enforce SDK CallToolResult + related-task and MRTR receipts."""
    if isinstance(payload, dict):
        data = dict(payload)
    else:
        dump = getattr(payload, "model_dump", None)
        dumped = dump(by_alias=True, exclude_none=True) if callable(dump) else None
        if not isinstance(dumped, dict):
            raise ValueError("Malformed MCP tool result: expected a JSON object.")
        data = dict(dumped)

    if expected_task_id:
        meta = data.get("_meta")
        has_related = isinstance(meta, dict) and RELATED_TASK_META_KEY in meta
        if dialect == "sdk" and from_task_completed and not has_related:
            raise ValueError(
                f"Malformed MCP SDK task result: missing required _meta[{RELATED_TASK_META_KEY!r}] for task {expected_task_id!r}."
            )
        if has_related:
            related = meta[RELATED_TASK_META_KEY]
            related_id = related.get("taskId") if isinstance(related, dict) else None
            if type(related_id) is not str or related_id != expected_task_id:
                raise ValueError(
                    f"Malformed MCP tool result: related-task taskId {related_id!r} != expected {expected_task_id!r}."
                )

    raw_result_type = data.get("resultType")
    if raw_result_type is not None:
        if type(raw_result_type) is not str or raw_result_type != "complete":
            raise ValueError(f"Malformed MCP tool result: unsupported resultType {raw_result_type!r}.")

    # Upstream rmcp-client/src/tool_task.rs:378-386 valid empty receipt normalization
    # is restricted strictly to MRTR completed results (never SDK CallToolResult).
    unknown_keys = set(data) - _ALLOWED_TOOL_RESULT_KEYS
    if from_task_completed and dialect in {"mrtr", "auto"} and not unknown_keys and data.get("content") is None:
        if (
            len(data) == 0
            or isinstance(data.get("_meta"), dict)
            or (len(data) == 1 and data.get("resultType") == "complete")
        ):
            data["content"] = []

    if unknown_keys and not (
        isinstance(data.get("content"), list)
        or isinstance(data.get("structuredContent"), dict)
        or isinstance(data.get("isError"), bool)
    ):
        raise ValueError(f"Malformed MCP tool result: unrecognized keys {sorted(unknown_keys)}.")

    if "isError" in data and type(data["isError"]) is not bool:
        raise ValueError("Malformed MCP tool result: isError must be a boolean.")
    if "structuredContent" in data and data["structuredContent"] is not None and not isinstance(data["structuredContent"], dict):
        raise ValueError("Malformed MCP tool result: structuredContent must be an object or null.")

    if "content" not in data or not isinstance(data["content"], list):
        raise ValueError("Malformed MCP tool result: content must be a list.")
    for item in data["content"]:
        _validate_content_block(item)

    _validate_with_sdk_call_tool_result(data)
    return data


__all__ = [
    "CLIENT_CAPABILITIES_META_KEY", "DEFAULT_POLL_INTERVAL_SECONDS", "DEFAULT_TASK_TTL_MS",
    "McpTaskCapabilities", "McpTaskDialect", "McpTaskHandle", "RELATED_TASK_META_KEY", "TASKS_EXTENSION_ID",
    "as_dict", "build_mrtr_client_capabilities_meta", "build_task_call_params", "build_task_rpc_params",
    "detect_mcp_task_dialect", "extract_mcp_task_handle", "extract_tool_task_support",
    "inspect_mcp_task_capabilities", "poll_interval_from_payload", "require_opaque_task_id",
    "server_supports_mcp_tasks", "validate_mcp_tool_result", "verify_polled_task_id",
]
