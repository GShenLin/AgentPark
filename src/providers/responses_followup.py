from __future__ import annotations

import copy
from dataclasses import dataclass
from typing import Any

from src.providers.provider_message_policy import ProviderMessagePolicy
from src.providers.responses_input_items import (
    build_responses_function_call_output_item,
    build_responses_message_input_item,
)
from src.providers.tool_image_input import (
    build_image_tool_output,
    build_tool_image_responses_input_item,
)
from src.tool.tool_call_protocol import ToolCallEnvelope, ToolCallParseFailure, ensure_json_text


@dataclass(frozen=True)
class ResponsesFollowupRecord:
    """Immutable per-batch binding created directly when receipts are recorded."""

    followup_items: list[dict[str, Any]]
    batch_id: str
    tagged_in_messages: bool
    call_ids: tuple[str, ...]
    expected_entries: tuple[tuple[str, str, str, str, str | None], ...]
    embedded_outputs: dict[int, dict[str, Any]]
    image_items: tuple[dict[str, Any], ...]
    warning_items: tuple[dict[str, Any], ...]


def _frozen_arguments_for_batch(
    runtime: Any,
    execution_list: list[Any],
    function_calls: list[Any] | None,
    batch_id: str,
) -> dict[int, str]:
    arguments_by_index: dict[int, str] = {}
    if isinstance(function_calls, list) and len(function_calls) == len(execution_list):
        parse_error_replay = getattr(
            runtime,
            "_TOOL_ARGUMENTS_PARSE_ERROR_REPLAY",
            {"_agentpark_protocol_error": "tool_arguments_json_parse_failed"},
        )
        for index, call in enumerate(function_calls):
            if isinstance(call, ToolCallParseFailure):
                arguments_by_index[index] = ensure_json_text(parse_error_replay)
            elif isinstance(call, ToolCallEnvelope):
                arguments_by_index[index] = ensure_json_text(call.arguments_json)
            elif hasattr(call, "arguments_json"):
                arguments_by_index[index] = ensure_json_text(call.arguments_json)
        if len(arguments_by_index) == len(execution_list):
            return arguments_by_index

    messages = getattr(runtime, "messages", None)
    if not isinstance(messages, list) or not batch_id:
        return arguments_by_index
    for message in reversed(messages):
        if ProviderMessagePolicy.tool_batch_id(message) != batch_id:
            continue
        if str(message.get("role") or "").strip().lower() != "assistant":
            continue
        tool_calls = message.get("tool_calls")
        if isinstance(tool_calls, list) and len(tool_calls) == len(execution_list):
            for index, call in enumerate(tool_calls):
                function_item = call.get("function") if isinstance(call, dict) else None
                if isinstance(function_item, dict):
                    raw_args = function_item.get("arguments")
                    arguments_by_index[index] = ensure_json_text(raw_args if raw_args is not None else {})
        break
    return arguments_by_index


def build_responses_followup_result(
    runtime: Any,
    executions,
    *,
    function_calls: list[Any] | None = None,
) -> ResponsesFollowupRecord:
    execution_list = executions if isinstance(executions, list) else []
    batch_id = ProviderMessagePolicy.new_tool_batch_id()
    messages = getattr(runtime, "messages", None)
    tagged_in_messages = isinstance(messages, list)
    ProviderMessagePolicy.tag_tool_batch_assistant_message(messages, execution_list, batch_id)
    frozen_arguments = _frozen_arguments_for_batch(runtime, execution_list, function_calls, batch_id)

    prepared: list[tuple[int, Any, Any, str]] = []
    non_retry_warnings: list[tuple[str, str]] = []
    for index, execution in enumerate(execution_list):
        model_output = runtime._responses_tool_output(execution)
        receipt_id = ProviderMessagePolicy.new_tool_receipt_id()
        ProviderMessagePolicy.record_tagged_message(
            runtime,
            runtime.Message,
            "tool",
            model_output,
            batch_id=batch_id,
            receipt_id=receipt_id,
            tool_call_id=execution.call_id,
            name=execution.func_name,
        )
        non_retry_warn = runtime._build_non_retryable_tool_warning(execution.func_name, execution.cleaned_result)
        if non_retry_warn:
            non_retry_warnings.append((receipt_id, non_retry_warn))
        prepared.append((index, execution, model_output, receipt_id))

    warning_items: list[dict[str, Any]] = []
    for receipt_id, non_retry_warn in non_retry_warnings:
        ProviderMessagePolicy.record_tagged_message(
            runtime,
            runtime.RuntimeInstruction,
            non_retry_warn,
            batch_id=batch_id,
            receipt_id=receipt_id,
        )
        warning_items.append(
            build_responses_message_input_item(
                role="developer",
                content=[{"type": "input_text", "text": non_retry_warn}],
            )
        )

    output_items: list[dict[str, Any]] = []
    image_items: list[dict[str, Any]] = []
    call_ids: list[str] = []
    expected_entries: list[tuple[str, str, str, str, str | None]] = []
    embedded_outputs: dict[int, dict[str, Any]] = {}

    for index, execution, model_output, receipt_id in prepared:
        call_id = str(execution.call_id or "").strip()
        func_name = str(execution.func_name or "").strip()
        output_images = [image for image in execution.images if image.get("placement") == "tool_output"]
        if output_images and not call_id:
            raise ValueError("Image tool output requires a call ID")
        if call_id:
            runtime._validate_responses_followup_call_id(call_id)
            output_item = (
                build_image_tool_output(call_id, model_output, output_images)
                if output_images
                else build_responses_function_call_output_item(call_id, model_output)
            )
            entry_offset = len(expected_entries)
            output_items.append(output_item)
            call_ids.append(call_id)
            if func_name:
                plain_output = ensure_json_text(model_output)
                expected_entries.append(
                    (call_id, func_name, plain_output, receipt_id, frozen_arguments.get(index))
                )
                if output_images:
                    embedded_outputs[entry_offset] = copy.deepcopy(output_item)
        for image_data in execution.images:
            if image_data.get("placement") == "tool_output":
                continue
            image_item = build_tool_image_responses_input_item(image_data)
            if image_item is not None:
                image_items.append(image_item)

    record = ResponsesFollowupRecord(
        followup_items=[*output_items, *image_items],
        batch_id=batch_id if tagged_in_messages else "",
        tagged_in_messages=tagged_in_messages,
        call_ids=tuple(call_ids),
        expected_entries=tuple(expected_entries),
        embedded_outputs=embedded_outputs,
        image_items=tuple(copy.deepcopy(item) for item in image_items),
        warning_items=tuple(warning_items),
    )
    host = getattr(runtime, "host", runtime)
    try:
        setattr(host, "_last_responses_followup_record", record)
    except Exception:
        pass
    return record


def build_responses_followup_items(runtime: Any, executions) -> list[dict[str, Any]]:
    return build_responses_followup_result(runtime, executions).followup_items
