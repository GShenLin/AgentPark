"""Persist native message boundaries before publishing their Live handoff."""
from pathlib import Path
from collections.abc import Callable

from src.message_protocol import normalize_envelope
from src.node_storage.node_memory_store import append_node_memory_entry_once
from .contracts import HarnessContext


def persisting_event_handler(context: HarnessContext, callback: Callable[[dict], None] | None) -> Callable[[dict], None]:
    def handle(event: dict) -> None:
        if event["type"] == "node_assistant_message_committed":
            persist_assistant_message(event, context.node_directory, str(context.values.get("task_id") or ""))
        if callback:
            callback(event)
    return handle


def persist_assistant_message(event: dict, node_directory: str, trace_id: str) -> None:
    message_id, text = event.get("message_id"), event.get("text")
    role = event.get("role") or "assistant"
    if role not in {"assistant", "assistant_progress"}:
        raise ValueError(f"Unsupported committed assistant message role: {role!r}")
    extra_parts = event.get("parts") if isinstance(event.get("parts"), list) else []
    if not isinstance(message_id, str) or not message_id or not isinstance(text, str) or (
        not text.strip() and not extra_parts
    ):
        raise ValueError("Committed assistant message requires a non-empty message_id and text or parts.")
    root = Path(node_directory)
    text_value = text.strip() if role == "assistant_progress" else text
    parts = [*([{"type": "text", "text": text_value}] if text.strip() else []), *extra_parts]
    if role == "assistant_progress" and not any(
        isinstance(part, dict)
        and part.get("type") == "meta"
        and isinstance(part.get("meta"), dict)
        and part["meta"].get("kind") == "assistant_progress"
        for part in parts
    ):
        parts.append({"type": "meta", "meta": {"kind": "assistant_progress", "context_policy": "exclude"}})
    message = normalize_envelope(
        {"id": message_id, "role": role, "trace_id": trace_id, "parts": parts},
        default_role=role,
    )
    append_node_memory_entry_once(str(root / "memory.md"), str(root / "messages.jsonl"), role, message)
