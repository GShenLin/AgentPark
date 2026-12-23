"""Transient per-batch Responses request items separated from persistent message history."""
from __future__ import annotations

import copy
from dataclasses import dataclass
from typing import Any

from src.providers.provider_message_policy import ProviderMessagePolicy
from src.providers.responses_followup import ResponsesFollowupRecord
from src.providers.responses_input_items import build_responses_message_input_item
from src.tool.tool_call_protocol import ensure_json_text


@dataclass(frozen=True)
class ResponsesItemOrigin:
    batch_id: str
    receipt_id: str
    receipt_name: str = ""


@dataclass(frozen=True)
class ResponsesBatchExpectedEntry:
    call_id: str
    func_name: str
    plain_output: str
    receipt_id: str = ""
    arguments_json: str | None = None


@dataclass(frozen=True)
class ResponsesBatchTransient:
    """Transient wire items belonging to one executed Responses tool batch.

    Base64 images, native `placement="tool_output"` image outputs, and stream-interruption
    recovery notices must reach the first model request that processes this batch—whether
    sent via explicit continuation or rebuilt from message history for a compaction gate—
    without ever being persisted into `agent.messages` or leaking across batches.
    """

    call_ids: tuple[str, ...]
    expected_entries: tuple[ResponsesBatchExpectedEntry, ...]
    embedded_outputs: dict[int, dict[str, Any]]
    image_items: tuple[dict[str, Any], ...]
    warning_items: tuple[dict[str, Any], ...]
    batch_id: str = ""
    recovery_notice: dict[str, Any] | None = None

    def has_rebuild_overlay(self) -> bool:
        return bool(self.embedded_outputs or self.image_items or self.recovery_notice is not None)

    def trailing_rebuild_items(self) -> list[dict[str, Any]]:
        items = [copy.deepcopy(item) for item in self.image_items]
        if self.recovery_notice is not None:
            items.append(copy.deepcopy(self.recovery_notice))
        return items


def build_transient_from_followup_record(
    record: ResponsesFollowupRecord,
    *,
    recovered: Any = None,
) -> ResponsesBatchTransient:
    recovery_notice = copy.deepcopy(recovered.notice) if recovered is not None else None
    entries = tuple(
        ResponsesBatchExpectedEntry(
            call_id=call_id,
            func_name=func_name,
            plain_output=plain_output,
            receipt_id=receipt_id,
            arguments_json=arguments_json,
        )
        for call_id, func_name, plain_output, receipt_id, arguments_json in record.expected_entries
    )
    return ResponsesBatchTransient(
        call_ids=record.call_ids,
        expected_entries=entries,
        embedded_outputs={idx: copy.deepcopy(item) for idx, item in record.embedded_outputs.items()},
        image_items=tuple(copy.deepcopy(item) for item in record.image_items),
        warning_items=tuple(copy.deepcopy(item) for item in record.warning_items),
        batch_id=record.batch_id,
        recovery_notice=recovery_notice,
    )


def _record_matches_executions(record: Any, execution_list: list[Any]) -> bool:
    if not isinstance(record, ResponsesFollowupRecord):
        return False
    expected_pairs = [
        (str(getattr(ex, "call_id", "") or "").strip(), str(getattr(ex, "func_name", "") or "").strip())
        for ex in execution_list
        if str(getattr(ex, "call_id", "") or "").strip() and str(getattr(ex, "func_name", "") or "").strip()
    ]
    recorded_pairs = [(entry[0], entry[1]) for entry in record.expected_entries]
    return recorded_pairs == expected_pairs


def _plain_output_text(output_item: dict[str, Any]) -> str:
    output = output_item.get("output")
    if isinstance(output, str):
        return output
    if isinstance(output, list):
        first_text = next(
            (part.get("text") for part in output if isinstance(part, dict) and part.get("type") == "input_text"),
            "",
        )
        return ensure_json_text(first_text)
    return ensure_json_text(output)


def build_responses_batch_transient(
    runtime: Any,
    *,
    executions: object,
    followup_items: list[dict[str, Any]],
    recovered: Any = None,
) -> ResponsesBatchTransient:
    execution_list = executions if isinstance(executions, list) else []
    host = getattr(runtime, "host", runtime)
    recorded = getattr(host, "_last_responses_followup_record", None)
    if _record_matches_executions(recorded, execution_list):
        return build_transient_from_followup_record(recorded, recovered=recovered)

    recovery_notice = copy.deepcopy(recovered.notice) if recovered is not None else None
    call_ids: list[str] = []
    output_items: list[dict[str, Any]] = []
    image_items: list[dict[str, Any]] = []
    for item in followup_items:
        if not isinstance(item, dict):
            continue
        if recovered is not None and item is recovered.notice:
            continue
        if item.get("type") == "function_call_output":
            call_id = str(item.get("call_id") or "").strip()
            if call_id:
                call_ids.append(call_id)
                output_items.append(item)
        elif item.get("type") == "message" and item.get("role") == "user":
            image_items.append(copy.deepcopy(item))

    expected_entries: list[ResponsesBatchExpectedEntry] = []
    embedded_outputs: dict[int, dict[str, Any]] = {}
    warning_items: list[dict[str, Any]] = []
    output_cursor = 0
    for execution in execution_list:
        call_id = str(getattr(execution, "call_id", "") or "").strip()
        func_name = str(getattr(execution, "func_name", "") or "").strip()
        if call_id and output_cursor < len(output_items):
            output_item = output_items[output_cursor]
            if str(output_item.get("call_id") or "").strip() == call_id:
                entry_offset = len(expected_entries)
                if func_name:
                    expected_entries.append(
                        ResponsesBatchExpectedEntry(
                            call_id=call_id,
                            func_name=func_name,
                            plain_output=_plain_output_text(output_item),
                        )
                    )
                    if isinstance(output_item.get("output"), list):
                        embedded_outputs[entry_offset] = copy.deepcopy(output_item)
                output_cursor += 1
        warning = runtime._build_non_retryable_tool_warning(
            execution.func_name,
            getattr(execution, "cleaned_result", ""),
        )
        if warning:
            warning_items.append(
                build_responses_message_input_item(
                    role="developer",
                    content=[{"type": "input_text", "text": warning}],
                )
            )
    return ResponsesBatchTransient(
        call_ids=tuple(call_ids),
        expected_entries=tuple(expected_entries),
        embedded_outputs=embedded_outputs,
        image_items=tuple(image_items),
        warning_items=tuple(warning_items),
        batch_id="",
        recovery_notice=recovery_notice,
    )


def _find_matching_batch_start(
    items: list[dict[str, Any]],
    transient: ResponsesBatchTransient,
    item_origins: list[ResponsesItemOrigin] | None = None,
) -> int | None:
    expected_entries = transient.expected_entries
    count = len(expected_entries)
    if count <= 0 or len(items) < count * 2:
        return None
    if transient.batch_id and item_origins is None:
        return None
    if item_origins is not None and len(item_origins) != len(items):
        return None

    for start in range(len(items) - count * 2, -1, -1):
        calls_slice = items[start : start + count]
        outputs_slice = items[start + count : start + count * 2]
        if item_origins is not None and transient.batch_id:
            call_origins = item_origins[start : start + count]
            output_origins = item_origins[start + count : start + count * 2]
            if any(origin.batch_id != transient.batch_id for origin in call_origins):
                continue
            if any(
                origin.batch_id != transient.batch_id
                or (entry.receipt_id and origin.receipt_id != entry.receipt_id)
                or origin.receipt_name != entry.func_name
                for origin, entry in zip(output_origins, expected_entries)
            ):
                continue
        if all(
            isinstance(call_item, dict)
            and call_item.get("type") == "function_call"
            and str(call_item.get("call_id") or "").strip() == entry.call_id
            and str(call_item.get("name") or "").strip() == entry.func_name
            and (entry.arguments_json is None or call_item.get("arguments") == entry.arguments_json)
            for call_item, entry in zip(calls_slice, expected_entries)
        ) and all(
            isinstance(out_item, dict)
            and out_item.get("type") == "function_call_output"
            and str(out_item.get("call_id") or "").strip() == entry.call_id
            and out_item.get("output") == entry.plain_output
            for out_item, entry in zip(outputs_slice, expected_entries)
        ):
            return start
    return None


def apply_responses_batch_transient(
    items: list[dict[str, Any]],
    transient: ResponsesBatchTransient | None,
    *,
    item_origins: list[ResponsesItemOrigin] | None = None,
) -> list[dict[str, Any]]:
    rebuilt = list(items)
    if transient is None or not transient.has_rebuild_overlay() or not transient.expected_entries:
        return rebuilt

    start = _find_matching_batch_start(rebuilt, transient, item_origins=item_origins)
    if start is None:
        return rebuilt

    count = len(transient.expected_entries)
    output_start = start + count
    for offset in range(count):
        embedded = transient.embedded_outputs.get(offset)
        if embedded is not None:
            rebuilt[output_start + offset] = copy.deepcopy(embedded)

    trailing = transient.trailing_rebuild_items()
    if trailing:
        insert_at = output_start + count
        rebuilt[insert_at:insert_at] = trailing
    return rebuilt


def rebuild_responses_input_with_transient(
    runtime: Any,
    transient: ResponsesBatchTransient | None,
) -> list[dict[str, Any]]:
    if transient is None or not transient.has_rebuild_overlay():
        return runtime._build_responses_input(runtime._get_messages_with_memory())
    if not transient.batch_id:
        return runtime._build_responses_input(runtime._get_messages_with_memory())

    select_messages = getattr(runtime, "_select_messages_with_memory", None)
    if not callable(select_messages):
        return runtime._build_responses_input(runtime._get_messages_with_memory())

    from src.runtime_context.model_context import refresh_execution_messages
    raw_messages = refresh_execution_messages(runtime, select_messages())

    policy = ProviderMessagePolicy(instruction_role="developer")
    items: list[dict[str, Any]] = []
    origins: list[ResponsesItemOrigin] = []
    for raw_message in raw_messages if isinstance(raw_messages, list) else []:
        if not isinstance(raw_message, dict):
            continue
        role = str(raw_message.get("role") or "").strip().lower()
        origin = ResponsesItemOrigin(
            batch_id=ProviderMessagePolicy.tool_batch_id(raw_message),
            receipt_id=ProviderMessagePolicy.tool_receipt_id(raw_message),
            receipt_name=str(raw_message.get("name") or "").strip() if role in {"tool", "function"} else "",
        )
        normalized = policy.normalize_messages([raw_message])
        if not normalized:
            continue
        emitted = runtime._message_to_responses_input_item(normalized[0])
        if isinstance(emitted, list):
            items.extend(emitted)
            origins.extend([origin] * len(emitted))
        elif emitted is not None:
            items.append(emitted)
            origins.append(origin)
    return apply_responses_batch_transient(items, transient, item_origins=origins)


def build_explicit_continuation_items(
    continuation_items: list[dict[str, Any]],
    followup_items: list[dict[str, Any]],
    transient: ResponsesBatchTransient,
    mid_turn_user_items: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    return [
        *continuation_items,
        *followup_items,
        *(copy.deepcopy(item) for item in transient.warning_items),
        *mid_turn_user_items,
    ]


@dataclass(frozen=True)
class ResponsesToolFollowupTransition:
    current_input: list[dict[str, Any]]
    explicit_context_input: list[dict[str, Any]]
    tools_payload: list[dict[str, Any]]
    pending_batch_transient: ResponsesBatchTransient
    continuation_mode: str


def build_responses_tool_followup_transition(
    runtime: Any,
    *,
    executions: list[Any],
    continuation_items: list[dict[str, Any]],
    followup_items: list[dict[str, Any]],
    recovered: Any,
    explicit_context_input: list[dict[str, Any]],
    active_tools: Any,
    regular_active_tools: Any,
    web_search_mode: str,
    consume_mid_turn_input_items: Any,
    batch_transient: ResponsesBatchTransient | None = None,
) -> ResponsesToolFollowupTransition:
    transient = (
        batch_transient
        if batch_transient is not None
        else build_responses_batch_transient(
            runtime,
            executions=executions,
            followup_items=followup_items,
            recovered=recovered,
        )
    )
    gate_started = runtime._run_tool_context_compaction_gate_if_needed(executions)
    if runtime._session_context_compaction_active_now():
        tools_payload = runtime._build_responses_tools(
            runtime._session_context_compaction_active_tools(regular_active_tools),
            web_search_mode,
        )
    elif runtime._tool_context_compaction_gate_active_now():
        tools_payload = runtime._build_responses_tools(
            runtime._tool_context_compaction_active_tools(active_tools),
            web_search_mode,
        )
    else:
        tools_payload = runtime._build_responses_tools(regular_active_tools, web_search_mode)

    if gate_started or runtime._tool_context_compaction_gate_active_now():
        rebuilt = rebuild_responses_input_with_transient(runtime, transient)
        return ResponsesToolFollowupTransition(
            current_input=rebuilt,
            explicit_context_input=list(rebuilt),
            tools_payload=tools_payload,
            pending_batch_transient=transient,
            continuation_mode="tool_context_compaction_gate",
        )

    mid_turn_user_items = consume_mid_turn_input_items(runtime)
    next_explicit = explicit_context_input + build_explicit_continuation_items(
        continuation_items,
        followup_items,
        transient,
        mid_turn_user_items,
    )
    return ResponsesToolFollowupTransition(
        current_input=list(next_explicit),
        explicit_context_input=next_explicit,
        tools_payload=tools_payload,
        pending_batch_transient=transient,
        continuation_mode="explicit_context",
    )
