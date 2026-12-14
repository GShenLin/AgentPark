"""Function-call buffering and server-tool activity normalization for Responses streams."""
from __future__ import annotations

from typing import Any, Callable

from src.providers.responses_stream_events import (
    ResponsesFunctionCallArgumentsDelta,
    ResponsesFunctionCallStreamItem,
    ResponsesServerToolActivity,
    ResponsesStreamEvent,
    ResponsesStreamFailure,
)
from src.providers.server_tool_protocol import is_server_tool_item_type


def int_or_none(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except Exception:
        return None


def parse_server_tool_activity(
    event: dict[str, Any],
    event_type: str,
) -> ResponsesServerToolActivity | None:
    normalized_type = event_type.removeprefix("response.")
    parts = normalized_type.rsplit(".", 1)
    if len(parts) != 2:
        return None
    item_type, phase = parts
    if not is_server_tool_item_type(item_type):
        return None
    status_by_phase = {
        "queued": "queued",
        "in_progress": "in_progress",
        "searching": "in_progress",
        "generating": "in_progress",
        "partial_image": "in_progress",
        "completed": "completed",
        "failed": "failed",
    }
    status = status_by_phase.get(phase)
    if status is None:
        return None
    item_id = str(event.get("item_id") or event.get("call_id") or "").strip()
    item: dict[str, Any] = {
        "type": item_type,
        "id": item_id,
        "status": status,
    }
    for key in ("query", "prompt", "result", "revised_prompt"):
        value = event.get(key)
        if value is not None:
            item[key] = value
    action = event.get("action")
    if isinstance(action, dict):
        item["action"] = dict(action)
    partial_image_index = int_or_none(event.get("partial_image_index"))
    if partial_image_index is not None:
        item["partial_image_index"] = partial_image_index
    return ResponsesServerToolActivity(
        item_id=item_id,
        output_index=int_or_none(event.get("output_index")),
        item_type=item_type,
        status=status,
        item=item,
    )


class FunctionCallAccumulator:
    """Tracks streamed function-call deltas and item snapshots by item/call ID."""

    def __init__(self, failure_factory: Callable[..., ResponsesStreamFailure]) -> None:
        self._failure = failure_factory
        self._buckets: dict[str, dict[str, Any]] = {}
        self._keys_by_id: dict[str, str] = {}

    def arguments_delta(self, event: dict[str, Any], raw_type: str) -> list[ResponsesStreamEvent]:
        delta = event.get("delta")
        if not isinstance(delta, str):
            return [
                self._failure(
                    message="Responses function_call_arguments.delta event requires string delta",
                    code="invalid_function_call_arguments_delta",
                    event_type=raw_type,
                )
            ]
        item_id = str(event.get("item_id") or "").strip()
        call_id = str(event.get("call_id") or "").strip()
        if not item_id and not call_id:
            return [
                self._failure(
                    message="Responses function_call_arguments.delta is missing item_id or call_id",
                    code="missing_function_call_identity",
                    event_type=raw_type,
                )
            ]
        bucket = self._bucket_for_identity(item_id=item_id, call_id=call_id)
        if item_id:
            bucket["id"] = item_id
        if call_id:
            bucket["call_id"] = call_id
        bucket["arguments"] = str(bucket.get("arguments") or "") + delta
        bucket["arguments_seen"] = True
        return [
            ResponsesFunctionCallArgumentsDelta(
                item_id=str(bucket.get("id") or item_id),
                call_id=str(bucket.get("call_id") or call_id),
                delta=delta,
                arguments=str(bucket.get("arguments") or ""),
            )
        ]

    def arguments_done(self, event: dict[str, Any], raw_type: str) -> list[ResponsesStreamEvent]:
        item_id = str(event.get("item_id") or "").strip()
        call_id = str(event.get("call_id") or "").strip()
        if not item_id and not call_id:
            return [
                self._failure(
                    message="Responses function_call_arguments.done is missing item_id or call_id",
                    code="missing_function_call_identity",
                    event_type=raw_type,
                )
            ]
        arguments = event.get("arguments")
        if not isinstance(arguments, str):
            return [
                self._failure(
                    message="Responses function_call_arguments.done event requires string arguments",
                    code="invalid_function_call_arguments",
                    event_type=raw_type,
                )
            ]
        bucket = self._bucket_for_identity(item_id=item_id, call_id=call_id)
        if item_id:
            bucket["id"] = item_id
        if call_id:
            bucket["call_id"] = call_id
        bucket["arguments"] = arguments
        bucket["arguments_seen"] = True
        return []

    def merge_item(
        self,
        item: dict[str, Any],
        *,
        event: dict[str, Any],
        require_arguments: bool,
    ) -> ResponsesStreamFailure | None:
        item_id = str(item.get("id") or event.get("item_id") or "").strip()
        call_id = str(item.get("call_id") or "").strip()
        name = str(item.get("name") or "").strip()
        arguments = item.get("arguments")
        status = str(item.get("status") or "").strip()
        if arguments is not None and not isinstance(arguments, str):
            return self._failure(
                message="Responses function_call item requires string arguments",
                code="invalid_function_call_arguments",
                event_type=str(event.get("type") or ""),
            )
        bucket = self._bucket_for_identity(item_id=item_id, call_id=call_id)
        if item_id:
            bucket["id"] = item_id
        if call_id:
            bucket["call_id"] = call_id
        if name:
            bucket["name"] = name
        if arguments is not None:
            bucket["arguments"] = arguments
            bucket["arguments_seen"] = True
        if status:
            bucket["status"] = status
        if require_arguments:
            missing = [
                field_name
                for field_name, present in (
                    ("id", bool(str(bucket.get("id") or "").strip())),
                    ("call_id", bool(str(bucket.get("call_id") or "").strip())),
                    ("name", bool(str(bucket.get("name") or "").strip())),
                    ("arguments", bool(bucket.get("arguments_seen"))),
                )
                if not present
            ]
            if missing:
                return self._failure(
                    message="Responses function_call output_item.done is missing " + ", ".join(missing),
                    code="incomplete_function_call",
                    event_type=str(event.get("type") or ""),
                )
        return None

    def snapshot(self, *, item_id: str, call_id: str) -> ResponsesFunctionCallStreamItem | None:
        key = self._keys_by_id.get(item_id) or self._keys_by_id.get(call_id)
        bucket = self._buckets.get(key) if key else None
        if not isinstance(bucket, dict):
            return None
        return ResponsesFunctionCallStreamItem(
            id=str(bucket.get("id") or ""),
            call_id=str(bucket.get("call_id") or ""),
            name=str(bucket.get("name") or ""),
            arguments=str(bucket.get("arguments") or ""),
            status=str(bucket.get("status") or ""),
        )

    def _bucket_for_identity(self, *, item_id: str, call_id: str) -> dict[str, Any]:
        key = self._keys_by_id.get(item_id) or self._keys_by_id.get(call_id) or item_id or call_id
        bucket = self._buckets.get(key)
        if not isinstance(bucket, dict):
            bucket = {
                "id": "",
                "call_id": "",
                "name": "",
                "arguments": "",
                "arguments_seen": False,
                "status": "",
            }
            self._buckets[key] = bucket
        if item_id:
            self._keys_by_id[item_id] = key
        if call_id:
            self._keys_by_id[call_id] = key
        return bucket
