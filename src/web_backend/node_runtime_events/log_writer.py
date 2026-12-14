"""JSONL event persistence and runtime log emission helpers for NodeRuntimeEventSink."""
from __future__ import annotations

import os
import time
from datetime import datetime
from typing import TYPE_CHECKING

from src.node_storage.state_store import _append_jsonl_line, _preview_text
from src.runtime_context.provider_request_usage import (
    PROVIDER_REQUEST_COMPLETED_STAGE,
    PROVIDER_REQUEST_SUMMARY_STAGE,
)

from ..runtime_event_artifacts import compact_runtime_event_record
from .formatters import parse_provider_request_summary
from .protocols import NODE_RUNTIME_EVENTS_FILENAME

if TYPE_CHECKING:
    from .sink import NodeRuntimeEventSink


def node_runtime_events_path(sink: NodeRuntimeEventSink) -> str:
    if not sink.config_path:
        return ""
    node_dir = sink.conversation_directory or os.path.dirname(os.path.abspath(sink.config_path))
    if not node_dir:
        return ""
    return os.path.join(node_dir, NODE_RUNTIME_EVENTS_FILENAME)


def append_node_runtime_event_record(sink: NodeRuntimeEventSink, event_type: str, event: dict) -> None:
    payload: dict = {
        "ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f"),
        "at_epoch_ms": time.time_ns() / 1_000_000,
        "event": str(event_type or "").strip(),
        "graph_id": sink.graph_id,
        "node_instance_id": sink.node_id,
        "node_type_id": sink.node_type_id,
        "trace_id": sink.trace_id,
        "depth": sink.depth,
    }
    if isinstance(event, dict):
        payload["runtime_event"] = dict(event)
        stage = str(event.get("stage") or "").strip()
        if str(event.get("type") or "").strip() == "runtime_notice" and stage in {
            PROVIDER_REQUEST_SUMMARY_STAGE,
            PROVIDER_REQUEST_COMPLETED_STAGE,
        }:
            summary = parse_provider_request_summary(event.get("message"))
            if summary is not None:
                key = (
                    "provider_request_summary"
                    if stage == PROVIDER_REQUEST_SUMMARY_STAGE
                    else "provider_request_completion"
                )
                payload[key] = summary
    runtime_events_path = node_runtime_events_path(sink)
    durable_payload = compact_runtime_event_record(payload, runtime_events_path)
    _append_jsonl_line(runtime_events_path, durable_payload)


def append_node_runtime_log(
    sink: NodeRuntimeEventSink,
    event_type: str,
    *,
    level: str = "info",
    phase: str | None = None,
    message: str = "",
    **fields,
) -> None:
    if not callable(sink.append_runtime_log):
        return
    payload = {
        "trace_id": sink.trace_id,
        "node_instance_id": sink.node_id,
        "node_type_id": sink.node_type_id,
        "depth": sink.depth,
        "level": level,
        "phase": phase,
        "message": message,
    }
    for key, value in fields.items():
        if value is not None:
            payload[key] = value
    try:
        sink.append_runtime_log(sink.graph_id, event_type, **payload)
    except Exception as exc:
        warning = f"{type(exc).__name__}: {exc}"
        sink.log_graph_event(
            sink.graph_id,
            "runtime_event_emit_failed",
            trace_id=sink.trace_id,
            node_instance_id=sink.node_id,
            node_type_id=sink.node_type_id,
            runtime_event=event_type,
            error=_preview_text(warning, 1000),
        )


def append_tool_runtime_log(sink: NodeRuntimeEventSink, event: dict, event_type: str) -> None:
    tool_name = str(event.get("name") or "tool").strip() or "tool"
    call_id = str(event.get("call_id") or "").strip() or None
    provider = str(event.get("provider") or "").strip() or None
    if event_type == "tool_call_start":
        append_node_runtime_log(
            sink,
            event_type,
            phase="start",
            message=f"Tool started: {tool_name}",
            tool_name=tool_name,
            call_id=call_id,
            provider=provider,
            arguments=event.get("arguments") if isinstance(event.get("arguments"), dict) else None,
            event_time=event.get("event_time"),
            monotonic_ns=event.get("monotonic_ns"),
        )
        return

    error_text = str(event.get("error") or "").strip()
    result_preview = str(event.get("result_preview") or "").strip()
    status = str(event.get("status") or "completed").strip() or "completed"
    tail_raw = str(event.get("result_tail_preview") or "")
    append_node_runtime_log(
        sink,
        event_type,
        level="error" if error_text else "info",
        phase="end",
        message=f"Tool finished: {tool_name}",
        tool_name=tool_name,
        call_id=call_id,
        provider=provider,
        status=status,
        duration_ms=event.get("duration_ms"),
        error=_preview_text(error_text, 4000) if error_text else None,
        result_preview=_preview_text(result_preview, 4000) if result_preview else None,
        result_chars=event.get("result_chars"),
        result_preview_truncated=event.get("result_preview_truncated"),
        result_tail_preview=_preview_text(tail_raw, 4000) if tail_raw.strip() else None,
        result_tail_preview_truncated=event.get("result_tail_preview_truncated"),
        diagnostics=event.get("diagnostics") if isinstance(event.get("diagnostics"), list) else None,
        arguments=event.get("arguments") if isinstance(event.get("arguments"), dict) else None,
        event_time=event.get("event_time"),
        monotonic_ns=event.get("monotonic_ns"),
    )


def publish_progress_updated(sink: NodeRuntimeEventSink, event: dict, *, source_event: str, tool_name: str) -> None:
    sink.log_graph_event(
        sink.graph_id,
        "node_progress_updated",
        trace_id=sink.trace_id,
        node_instance_id=sink.node_id,
        node_type_id=sink.node_type_id,
        depth=sink.depth,
        source_event=str(source_event or "").strip(),
        tool_name=str(tool_name or "").strip() or None,
        call_id=str(event.get("call_id") or "").strip() or None,
        provider=str(event.get("provider") or "").strip() or None,
        status=str(event.get("status") or "").strip() or None,
    )


def emit_sink_runtime_event(sink: NodeRuntimeEventSink, event_name: str, payload: dict) -> None:
    if not callable(sink.emit_runtime_event):
        return
    try:
        sink.emit_runtime_event(
            event=event_name,
            graph_id=sink.graph_id,
            node_id=sink.node_id,
            node_type_id=sink.node_type_id,
            trace_id=sink.trace_id,
            payload={
                **dict(payload),
                "runtime_events_path": node_runtime_events_path(sink),
            },
        )
    except Exception:
        return
