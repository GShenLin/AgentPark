"""Typed Python facade over compiled Rust JSONL scanners."""
from __future__ import annotations

try:
    from src.native import _agentpark_native as _native
except ImportError:
    _native = None

index_messages_jsonl_incremental = getattr(_native, "index_messages_jsonl_incremental", None)
scan_runtime_usage_lines_incremental = getattr(_native, "scan_runtime_usage_lines_incremental", None)
extract_runtime_usage_incremental = getattr(_native, "extract_runtime_usage_incremental", None)
scan_record_ids = getattr(_native, "scan_record_ids", None)
scan_jsonl_lines_for_roles = getattr(_native, "scan_jsonl_lines_for_roles", None)
read_jsonl_tail_lines = getattr(_native, "read_jsonl_tail_lines", None)
append_jsonl_batch_rotating = getattr(_native, "append_jsonl_batch_rotating", None)


def is_available() -> bool:
    return (
        index_messages_jsonl_incremental is not None
        and extract_runtime_usage_incremental is not None
        and scan_record_ids is not None
        and scan_jsonl_lines_for_roles is not None
        and read_jsonl_tail_lines is not None
    )
