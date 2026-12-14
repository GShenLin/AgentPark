"""Tool call and server-tool activity handling for NodeRuntimeEventSink."""
from __future__ import annotations

from typing import TYPE_CHECKING

from src.node_storage.state_store import _preview_text, _set_node_config_runtime_event

from .formatters import (
    is_failed_tool_event,
    persistence_failures,
    server_tool_history_event,
    server_tool_live_block,
)
from .log_writer import (
    append_node_runtime_event_record,
    append_node_runtime_log,
    append_tool_runtime_log,
    emit_sink_runtime_event,
    publish_progress_updated,
)

if TYPE_CHECKING:
    from .sink import NodeRuntimeEventSink


def _remember_tool_call_event(sink: NodeRuntimeEventSink, event: dict, event_type: str) -> None:
    call_id = str(event.get("call_id") or "").strip()
    if not call_id or event_type != "tool_call_start":
        return
    if sink.active_tool_calls is None:
        sink.active_tool_calls = {}
    sink.active_tool_calls[call_id] = dict(event)


def _merged_tool_call_event(sink: NodeRuntimeEventSink, event: dict) -> dict:
    call_id = str(event.get("call_id") or "").strip()
    if not call_id or sink.active_tool_calls is None:
        return dict(event)
    start_event = sink.active_tool_calls.pop(call_id, None)
    if not isinstance(start_event, dict):
        return dict(event)
    merged = dict(start_event)
    merged.update(dict(event))
    return merged


def _handle_tool_history_persistence_failure(sink: NodeRuntimeEventSink, exc: Exception) -> str:
    warning = f"{type(exc).__name__}: {exc}"
    sink.log_graph_event(
        sink.graph_id,
        "node_memory_persist_failed",
        trace_id=sink.trace_id,
        node_instance_id=sink.node_id,
        node_type_id=sink.node_type_id,
        depth=sink.depth,
        target="tool_history",
        error=_preview_text(warning, 1000),
        failures=persistence_failures(exc),
    )
    if callable(sink.publish_live_event):
        sink.publish_live_event(
            sink.graph_id,
            sink.node_id,
            "runtime_notice",
            {
                "type": "runtime_notice",
                "source": "node_memory",
                "stage": "tool_history_persist",
                "message": f"Tool history persistence failed: {_preview_text(warning, 500)}",
            },
            trace_id=sink.trace_id,
        )
    return warning


def handle_server_tool_activity(sink: NodeRuntimeEventSink, event: dict) -> None:
    _set_node_config_runtime_event(sink.config_path, event)
    append_node_runtime_event_record(sink, "server_tool_activity", event)
    tool_type = str(event.get("tool_type") or "server_tool").strip() or "server_tool"
    status = str(event.get("status") or "in_progress").strip() or "in_progress"
    call_id = str(event.get("call_id") or "").strip()
    terminal_status = status in {"completed", "failed", "error", "cancelled", "timeout"}
    live_block_id = f"server_tool:{call_id}"
    if call_id and sink.tool_live_activity_gate is not None and callable(sink.update_live_activity):
        if terminal_status:
            terminal_update = None
            if tool_type != "web_search":
                terminal_block = server_tool_live_block(event, tool_type=tool_type, status=status)
                terminal_update = lambda: sink.update_live_activity(
                    sink.graph_id, sink.node_id, terminal_block, trace_id=sink.trace_id, event=event
                )
            sink.tool_live_activity_gate.finish(live_block_id, when_visible=terminal_update)
        else:
            live_block = server_tool_live_block(event, tool_type=tool_type, status=status)
            if sink.response_id:
                live_block["response_id"] = sink.response_id
            sink.tool_live_activity_gate.start(
                live_block_id,
                show=lambda: sink.update_live_activity(
                    sink.graph_id, sink.node_id, live_block, trace_id=sink.trace_id, event=event
                ),
                hide=lambda: sink.remove_live_activity(
                    sink.graph_id, sink.node_id, live_block_id, trace_id=sink.trace_id, event=event
                )
                if callable(sink.remove_live_activity)
                else None,
            )
    append_node_runtime_log(
        sink,
        "server_tool_activity",
        phase=status,
        message=f"Server tool {status}: {tool_type}",
        tool_name=tool_type,
        call_id=call_id or None,
        provider=str(event.get("provider") or "").strip() or None,
        status=status,
    )
    sink.log_graph_event(
        sink.graph_id,
        "server_tool_activity",
        trace_id=sink.trace_id,
        node_instance_id=sink.node_id,
        node_type_id=sink.node_type_id,
        depth=sink.depth,
        tool_name=tool_type,
        call_id=call_id or None,
        provider=str(event.get("provider") or "").strip() or None,
        status=status,
    )
    if terminal_status:
        if sink.completed_server_tool_calls is None:
            sink.completed_server_tool_calls = set()
        if call_id not in sink.completed_server_tool_calls:
            try:
                sink.append_tool_call_entry(
                    sink.graph_id, sink.node_id, server_tool_history_event(event, tool_type=tool_type, status=status)
                )
            except Exception as exc:
                _handle_tool_history_persistence_failure(sink, exc)
            else:
                sink.completed_server_tool_calls.add(call_id)
                publish_progress_updated(sink, event, source_event="server_tool_activity", tool_name=tool_type)
    if callable(sink.publish_live_event):
        sink.publish_live_event(sink.graph_id, sink.node_id, "server_tool_activity", event, trace_id=sink.trace_id)


def handle_tool_call_event(sink: NodeRuntimeEventSink, event: dict, event_type: str):
    _set_node_config_runtime_event(sink.config_path, event)
    _remember_tool_call_event(sink, event, event_type)
    error_text = str(event.get("error") or "").strip()
    result_preview = str(event.get("result_preview") or "").strip()
    if event_type == "tool_call_start":
        append_tool_runtime_log(sink, event, event_type)
        call_id = str(event.get("call_id") or "").strip()
        if call_id and sink.tool_live_activity_gate is not None and callable(sink.update_live_activity):
            block_id = f"tool_call:{call_id}"
            block = {
                "id": block_id,
                "type": "tool_call",
                "label": str(event.get("name") or "tool").strip() or "tool",
                "status": "running",
                "provider": str(event.get("provider") or "").strip(),
                "call_id": call_id,
                "arguments": event.get("arguments") if isinstance(event.get("arguments"), dict) else None,
            }
            if sink.response_id:
                block["response_id"] = sink.response_id
            sink.tool_live_activity_gate.start(
                block_id,
                show=lambda: sink.update_live_activity(
                    sink.graph_id, sink.node_id, block, trace_id=sink.trace_id, event=event
                ),
                hide=lambda: sink.remove_live_activity(
                    sink.graph_id, sink.node_id, block_id, trace_id=sink.trace_id, event=event
                )
                if callable(sink.remove_live_activity)
                else None,
            )
    sink.log_graph_event(
        sink.graph_id,
        event_type,
        trace_id=sink.trace_id,
        node_instance_id=sink.node_id,
        node_type_id=sink.node_type_id,
        depth=sink.depth,
        tool_name=str(event.get("name") or "tool").strip() or "tool",
        call_id=str(event.get("call_id") or "").strip() or None,
        provider=str(event.get("provider") or "").strip() or None,
        status=str(event.get("status") or "").strip() or None,
        duration_ms=event.get("duration_ms"),
        error=_preview_text(error_text, 1000) if error_text else None,
        result_preview=_preview_text(result_preview, 1000) if result_preview else None,
    )
    if event_type == "tool_call_end":
        merged = _merged_tool_call_event(sink, event)
        call_id = str(merged.get("call_id") or "").strip()
        if call_id and sink.tool_live_activity_gate is not None:
            sink.tool_live_activity_gate.finish(f"tool_call:{call_id}")
        append_tool_runtime_log(sink, merged, event_type)
        persistence_warning = ""
        try:
            sink.append_tool_call_entry(sink.graph_id, sink.node_id, merged)
        except Exception as exc:
            persistence_warning = _handle_tool_history_persistence_failure(sink, exc)
            merged = dict(merged)
            merged["memory_persistence_warning"] = persistence_warning
            _set_node_config_runtime_event(sink.config_path, merged)
        else:
            publish_progress_updated(
                sink, merged, source_event=event_type, tool_name=str(merged.get("name") or "tool").strip() or "tool"
            )
        append_node_runtime_event_record(sink, event_type, merged)
        if is_failed_tool_event(merged):
            emit_sink_runtime_event(sink, "ToolFailure", merged)
        if callable(sink.publish_live_event):
            sink.publish_live_event(sink.graph_id, sink.node_id, event_type, merged, trace_id=sink.trace_id)
        if persistence_warning:
            return {"memory_persistence_warning": persistence_warning}
        return None
    append_node_runtime_event_record(sink, event_type, event)
    if callable(sink.publish_live_event):
        sink.publish_live_event(sink.graph_id, sink.node_id, event_type, event, trace_id=sink.trace_id)
    return None
