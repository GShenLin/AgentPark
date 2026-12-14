"""Response boundaries inside one continuous native Harness execution.

The native producer owns cumulative text. The live store projects only the text
after the latest admitted input and retains earlier response snapshots. Tool IDs
keep their original response owner even when completion arrives after a redirect.
"""
from __future__ import annotations

from copy import deepcopy
from src.node_stream_protocol import build_node_response_started


RESPONSE_FIELDS = ("response_id", "response_input_message_ids", "response_input_trace_id", "completed_responses", "committed_message_id")


def response_payload(item: dict) -> dict:
    return {key: deepcopy(item[key]) for key in RESPONSE_FIELDS if key in item}


def commit_assistant_message(current: dict, event: dict) -> dict:
    """Move completed text to durable history while keeping the task/tools live."""
    message_id = event.get("message_id")
    if not isinstance(message_id, str) or not message_id:
        raise ValueError("Committed assistant message requires message_id.")
    reset = event.get("stream_reset") is True
    return {
        "committed_message_id": message_id,
        "text_prefix": "" if reset else current.get("source_text", current.get("text", "")),
        "thinking_text_prefix": "" if reset else current.get("source_thinking_text", current.get("thinking_text", "")),
        **({"source_text": "", "source_thinking_text": ""} if reset else {}),
        "text": "", "thinking_text": "", "snapshot_required": True,
        "completed_responses": [{**response, "text": "", "thinking_text": ""}
                                for response in current.get("completed_responses", [])],
        "is_streaming": True,
    }


def start_response(current: dict, event: dict) -> dict:
    ids = build_node_response_started(event.get("input_message_ids"))["input_message_ids"]
    completed = list(current.get("completed_responses", []))
    if current.get("response_id"):
        completed.append({
            "id": current["response_id"],
            "input_message_ids": current["response_input_message_ids"],
            "input_trace_id": current.get("response_input_trace_id", ""),
            "text": current.get("text", ""),
            "thinking_text": current.get("thinking_text", ""),
            "activity_blocks": current.get("activity_blocks", []),
            "is_streaming": False,
        })
    return {
        "response_id": ids[-1],
        "response_input_message_ids": list(ids),
        "response_input_trace_id": str(event.get("input_trace_id") or ""),
        "completed_responses": completed,
        "text_prefix": current.get("source_text", current.get("text", "")),
        "thinking_text_prefix": current.get("source_thinking_text", current.get("thinking_text", "")),
        "text": "", "thinking_text": "", "activity_blocks": [],
        "live_delta": "", "thinking_delta": "", "snapshot_required": True,
        "activity_blocks_changed": True, "is_streaming": True,
    }


def project_response_text(current: dict, field: str, source: str) -> tuple[str, dict]:
    prefix = str(current.get(f"{field}_prefix") or "")
    # A producer may explicitly replace its cumulative buffer (e.g. authoritative
    # native final text). A replacement starts at the current response's origin.
    if not source.startswith(prefix):
        prefix = ""
    return source[len(prefix):], {f"source_{field}": source, f"{field}_prefix": prefix}


def update_completed_activity(current: dict, block_id: str, block: dict | None) -> dict | None:
    completed = current.get("completed_responses", [])
    for response_index, response in enumerate(completed):
        for block_index, existing in enumerate(response["activity_blocks"]):
            if existing["id"] != block_id:
                continue
            responses = list(completed)
            blocks = list(response["activity_blocks"])
            if block is None:
                blocks.pop(block_index)
            else:
                blocks[block_index] = merge_activity(existing, block)
            responses[response_index] = {**response, "activity_blocks": blocks}
            return {"completed_responses": responses, "snapshot_required": True}
    # A delayed activity can first become visible after its response was closed.
    if block and block.get("response_id"):
        for response_index, response in enumerate(completed):
            if response["id"] == block["response_id"]:
                responses = list(completed)
                responses[response_index] = {**response, "activity_blocks": [*response["activity_blocks"], block]}
                return {"completed_responses": responses, "snapshot_required": True}
    return None


def merge_activity(existing: dict, block: dict) -> dict:
    merged = {**existing, **block}
    for field in ("action", "details"):
        if isinstance(existing.get(field), dict) and isinstance(block.get(field), dict):
            merged[field] = {**existing[field], **block[field]}
    return merged
