"""Dynamic function tool contracts and JSON-RPC wire safety for Codex app-server."""
from __future__ import annotations

from collections.abc import Callable, Sequence
import copy
from dataclasses import dataclass
import json
import logging
import threading
from typing import Any

logger = logging.getLogger(__name__)
MAX_JSON_NESTING_DEPTH = 127
GENERIC_TOOL_FAILURE_TEXT = "Tool failed"


def generic_tool_failure_response() -> dict[str, Any]:
    """Return a generic tool failure response without leaking host internals."""
    return {
        "success": False,
        "contentItems": [{"type": "inputText", "text": GENERIC_TOOL_FAILURE_TEXT}],
    }


def _contains_unpaired_surrogate(text: str) -> bool:
    for ch in text:
        code = ord(ch)
        if 0xD800 <= code <= 0xDFFF:
            return True
    return False


def sanitize_usv_string(text: str) -> str:
    """Replace unpaired UTF-16 surrogates with U+FFFD so Rust serde_json accepts the text."""
    if not _contains_unpaired_surrogate(text):
        return text
    return "".join("\uFFFD" if 0xD800 <= ord(ch) <= 0xDFFF else ch for ch in text)


def _validate_wire_value(value: Any, depth: int) -> None:
    if isinstance(value, str):
        if _contains_unpaired_surrogate(value):
            raise ValueError("Invalid Unicode in App Server request: unpaired UTF-16 surrogate")
        return
    if isinstance(value, dict):
        next_depth = depth + 1
        if next_depth > MAX_JSON_NESTING_DEPTH:
            raise ValueError(
                f"App Server request exceeds the JSON nesting limit of {MAX_JSON_NESTING_DEPTH} containers"
            )
        for key, item in value.items():
            if isinstance(key, str) and _contains_unpaired_surrogate(key):
                raise ValueError("Invalid Unicode in App Server request: unpaired UTF-16 surrogate")
            _validate_wire_value(item, next_depth)
        return
    if isinstance(value, (list, tuple)):
        next_depth = depth + 1
        if next_depth > MAX_JSON_NESTING_DEPTH:
            raise ValueError(
                f"App Server request exceeds the JSON nesting limit of {MAX_JSON_NESTING_DEPTH} containers"
            )
        for item in value:
            _validate_wire_value(item, next_depth)


def serialize_app_server_message(payload: dict[str, Any]) -> bytes:
    """Validate nesting depth and Unicode scalar values before encoding a JSON-RPC line."""
    _validate_wire_value(payload, 0)
    line = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n"
    return line.encode("utf-8")


@dataclass(frozen=True)
class DynamicToolCallContext:
    call_id: str
    thread_id: str
    turn_id: str
    cancel_event: threading.Event


@dataclass(frozen=True)
class CodexDynamicTool:
    """Host-process function tool callable directly or from Codex Code Mode."""

    name: str
    description: str
    input_schema: dict[str, Any]
    execute: Callable[[Any, DynamicToolCallContext], str]

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not self.name.strip():
            raise ValueError("Dynamic tool name must be a non-empty string.")
        if not isinstance(self.description, str):
            raise ValueError(f"Dynamic tool {self.name!r} description must be a string.")
        if not isinstance(self.input_schema, dict):
            raise ValueError(f"Dynamic tool {self.name!r} input_schema must be a JSON Schema object.")
        if not callable(self.execute):
            raise ValueError(f"Dynamic tool {self.name!r} execute handler must be callable.")


class DynamicToolRegistry:
    """Separate serializable tool definitions from per-turn host callbacks."""

    def __init__(
        self,
        tools: Sequence[CodexDynamicTool] = (),
        *,
        registered_definitions: Sequence[dict[str, Any]] | None = None,
    ) -> None:
        definitions: list[dict[str, Any]] = []
        handlers: dict[str, Callable[[Any, DynamicToolCallContext], str]] = {}
        registered = (
            tuple(copy.deepcopy(spec) for spec in registered_definitions)
            if registered_definitions is not None
            else None
        )
        for tool in tools:
            if not isinstance(tool, CodexDynamicTool):
                raise TypeError(f"Expected CodexDynamicTool, got {type(tool).__name__}")
            if tool.name in handlers:
                raise ValueError(f"Duplicate tool name: {tool.name}")
            definition: dict[str, Any] = {
                "type": "function",
                "name": tool.name,
                "description": tool.description,
                "inputSchema": copy.deepcopy(tool.input_schema),
                "deferLoading": False,
            }
            if registered is not None and not any(spec == definition for spec in registered):
                raise ValueError(
                    f'Tool "{tool.name}" differs from this thread\'s initial tools. '
                    "Start a new thread to change tool definitions."
                )
            definitions.append(definition)
            handlers[tool.name] = tool.execute
        self.definitions: tuple[dict[str, Any], ...] = tuple(definitions)
        self.registered_definitions: tuple[dict[str, Any], ...] | None = registered
        self._handlers = handlers

    def mark_registered(self) -> tuple[dict[str, Any], ...]:
        self.registered_definitions = self.definitions
        return self.definitions

    def execute_call(
        self,
        params: dict[str, Any],
        cancel_event: threading.Event,
    ) -> dict[str, Any]:
        """Run a host callback with exception isolation and USV string sanitization."""
        if params.get("namespace") or cancel_event.is_set():
            return generic_tool_failure_response()
        tool_name = params.get("tool")
        if not isinstance(tool_name, str):
            return generic_tool_failure_response()
        handler = self._handlers.get(tool_name)
        if handler is None:
            return generic_tool_failure_response()
        ctx = DynamicToolCallContext(
            call_id=str(params.get("callId") or ""),
            thread_id=str(params.get("threadId") or ""),
            turn_id=str(params.get("turnId") or ""),
            cancel_event=cancel_event,
        )
        try:
            output = handler(params.get("arguments"), ctx)
        except Exception as exc:
            # Never expose a host exception or stack trace to the model; record locally only.
            logger.warning("Codex dynamic tool %r failed (%s)", tool_name, type(exc).__name__)
            return generic_tool_failure_response()
        if cancel_event.is_set() or not isinstance(output, str):
            return generic_tool_failure_response()
        return {
            "success": True,
            "contentItems": [{"type": "inputText", "text": sanitize_usv_string(output)}],
        }


def sync_active_turn_scope(client: Any, thread_id: str, turn_ids: set[str] | None) -> None:
    setter = getattr(client, "set_active_turn", None)
    if callable(setter):
        setter(thread_id, turn_ids)


def clear_active_turn_tools(client: Any) -> None:
    cancel_all = getattr(client, "cancel_all_dynamic_tool_calls", None)
    if callable(cancel_all):
        cancel_all()
    clear_turn = getattr(client, "clear_active_turn", None)
    if callable(clear_turn):
        clear_turn()


def cancel_completed_dynamic_tool(client: Any, event: dict[str, Any]) -> None:
    if event.get("method") != "item/completed":
        return
    params = event.get("params")
    item = params.get("item") if isinstance(params, dict) else None
    if not isinstance(item, dict) or item.get("type") != "dynamicToolCall":
        return
    call_id = str(item.get("id") or "").strip()
    cancel_call = getattr(client, "cancel_dynamic_tool_call", None)
    if call_id and callable(cancel_call):
        cancel_call(call_id)


__all__ = [
    "CodexDynamicTool",
    "DynamicToolCallContext",
    "DynamicToolRegistry",
    "GENERIC_TOOL_FAILURE_TEXT",
    "MAX_JSON_NESTING_DEPTH",
    "cancel_completed_dynamic_tool",
    "clear_active_turn_tools",
    "generic_tool_failure_response",
    "sanitize_usv_string",
    "serialize_app_server_message",
    "sync_active_turn_scope",
]
