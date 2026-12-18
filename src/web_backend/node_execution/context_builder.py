"""Context assembly and cancellation wiring for a single node execution turn."""
from __future__ import annotations

import os
import time
from dataclasses import dataclass
from functools import partial
from typing import Any, Callable

from src.cron.schedule import CronWorkspace
from src.harness.registry import HARNESS_NODE_TYPES
from src.message_protocol import envelope_preview, envelope_text
from src.node_storage.node_execution_context import bind_node_storage_context
from src.node_storage.node_memory_store import append_node_memory_entry, append_node_tool_call_entry
from src.node_storage.node_mid_turn_inputs import consume_mid_turn_user_inputs
from src.node_storage.node_session_store import DEFAULT_SESSION_ID, live_target, session_id_for_item
from src.node_storage.state_store import (
    _finish_node_stop_requested,
    _is_node_stop_requested,
    _preview_text,
    _read_json_dict,
    _set_node_config_inflight,
    _set_node_config_last_message,
    _set_node_config_runtime_event,
    _transition_node_config_to_idle,
)
from src.runtime_cancellation import CancellationRequested
from src.runtime_events.workspace_changes import WorkspaceSnapshot

from ..group_task_runtime import extract_group_task_meta
from ..node_runtime_event_sink import NodeRuntimeEventSink


class NodeStopRequested(CancellationRequested):
    pass


@dataclass
class IterationState:
    safe_graph_id: str
    entry: str
    cfg: dict[str, Any]
    type_id: str
    config_path: str
    pending_item: dict[str, Any]
    pending_message: dict[str, Any]
    pending_full: str
    trace_id: str
    link_id: str
    from_node: str
    from_output_index: Any
    to_input_index: Any
    source: str
    depth: int
    visited: list[str]
    access_metadata: dict[str, str]
    restart_recovery: Any
    delivery_chain: tuple[str, ...]
    session_id: str
    uses_node_goal: bool
    session_claimed: bool
    memory_path: str
    messages_path: str
    context: dict[str, Any]
    live_store: Any
    live_key: str
    runtime_event_sink: NodeRuntimeEventSink
    cancel_event: Any
    started: float
    started_epoch_ms: int
    persist_memory: Callable[[str, dict[str, Any]], None]
    persist_tool: Callable[[str, str, dict[str, Any]], None]
    clear_unscoped_turn: Callable[..., None]
    stop_requested: Callable[[], bool]
    finish_stop_requested: Callable[[], bool]
    handle_runtime_event: Callable[[dict[str, Any]], None]
    workspace_change_snapshot: WorkspaceSnapshot | None = None


def prepare_iteration_state(
    runner: Any,
    *,
    safe_graph_id: str,
    entry: str,
    cfg: dict[str, Any],
    config_path: str,
    pending_item: dict[str, Any],
    session_claimed: bool,
    cron_workspace: CronWorkspace | None,
) -> IterationState | None:
    execution_started_at = time.time_ns() / 1_000_000
    (
        pending_message,
        trace_id,
        link_id,
        from_output_index,
        to_input_index,
        source,
        depth,
        visited,
    ) = runner._parse_pending_node_item(pending_item)
    from_node = str(pending_item.get("from") or "").strip()
    access_metadata = {
        key: str(pending_item.get(key) or "").strip()
        for key in ("_access_client_id", "_access_username", "_access_role", "_access_ip")
        if str(pending_item.get(key) or "").strip()
    }
    restart_recovery = pending_item.get("_restart_recovery")
    delivery_chain = tuple(pending_item.get("runtime_event_delivery_chain", ()))

    if os.path.exists(config_path):
        cfg = _read_json_dict(config_path)

    type_id = str(cfg.get("type_id") or "").strip()

    def clear_unscoped_turn(*, idle: bool = False) -> None:
        if not session_claimed:
            _set_node_config_inflight(config_path, None)
            if idle:
                _transition_node_config_to_idle(config_path)

    if not type_id:
        clear_unscoped_turn(idle=True)
        return None

    context: dict[str, Any] = {
        "task_id": trace_id,
        "graph_id": safe_graph_id,
        "node_instance_id": entry,
        "node_type_id": type_id,
        "input_index": to_input_index,
        "input_port_index": to_input_index,
        "from_output_index": from_output_index,
        "from_output_port_index": from_output_index,
        "source": source,
        "access_client_id": access_metadata.get("_access_client_id", ""),
        "access_username": access_metadata.get("_access_username", ""),
        "access_role": access_metadata.get("_access_role", ""),
        "access_ip": access_metadata.get("_access_ip", ""),
    }
    runner._inject_node_config_into_context(context, cfg)
    if cron_workspace is not None:
        context["cron_workspace"] = cron_workspace
        context["working_path"] = cron_workspace.path
    if isinstance(restart_recovery, dict):
        context["restart_recovery"] = restart_recovery

    session_id = session_id_for_item(pending_item)
    uses_node_goal = session_id == DEFAULT_SESSION_ID or pending_item.get("uses_node_goal") is True
    context["uses_node_goal"] = uses_node_goal
    if getattr(runner.core, "group_tasks", None) is not None:
        context["group_task_runtime"] = runner.core.group_tasks
    bind_node_storage_context(context, config_path, session_id)
    raw_consume_pending = partial(
        consume_mid_turn_user_inputs,
        context["node_config_path"],
        session_id=session_id,
        developer_only=type_id in HARNESS_NODE_TYPES and context["access_role"] != "nondeveloper",
    )

    def consume_pending_inputs() -> list[dict[str, Any]]:
        items = raw_consume_pending()
        group_tasks_runtime = getattr(runner.core, "group_tasks", None)
        if group_tasks_runtime is not None:
            for queued_item in items:
                if queued_item.get("source") == "group_task":
                    meta = extract_group_task_meta(queued_item.get("payload"))
                    if meta is not None:
                        group_tasks_runtime.mark_turn_started(
                            safe_graph_id,
                            entry,
                            meta["dispatch_id"],
                            member_session_id=session_id,
                        )
        return items

    context["consume_pending_user_inputs"] = consume_pending_inputs
    memory_path, messages_path = context["memory_path"], context["messages_path"]
    live_store, live_key = live_target(runner.core, entry, session_id)

    def bind_live(method: str):
        callback = getattr(live_store, method, None)
        if callback is None or live_key == entry:
            return callback
        return lambda graph, _node, *args, **kwargs: callback(graph, live_key, *args, **kwargs)

    def persist_memory(role: str, message: dict[str, Any]) -> None:
        if session_id == DEFAULT_SESSION_ID:
            runner._append_node_memory_entry(safe_graph_id, entry, role, message)
        else:
            append_node_memory_entry(memory_path, messages_path, role, message)

    def persist_tool(graph: str, node: str, event: dict[str, Any]) -> None:
        if session_id == DEFAULT_SESSION_ID:
            runner._append_node_tool_call_entry(graph, node, event)
        else:
            append_node_tool_call_entry(memory_path, messages_path, event)

    runner._log_graph_event(
        safe_graph_id,
        "node_dequeue",
        trace_id=trace_id,
        at_epoch_ms=execution_started_at,
        session_id=session_id,
        node_instance_id=entry,
        node_type_id=type_id,
        depth=depth,
        link_id=link_id or None,
        from_node=from_node or None,
        from_output_index=from_output_index,
        to_input_index=to_input_index,
        source=source or None,
        input_preview=_preview_text(envelope_preview(pending_message)),
    )
    pending_full = envelope_text(pending_message).strip()
    _set_node_config_runtime_event(config_path, None, reset_history=True)
    _set_node_config_last_message(config_path, pending_full or envelope_preview(pending_message))

    runtime_event_sink = NodeRuntimeEventSink(
        graph_id=safe_graph_id,
        node_id=entry,
        node_type_id=type_id,
        config_path=config_path,
        trace_id=trace_id,
        depth=depth,
        stream_last_text=str(pending_full or ""),
        log_graph_event=runner._log_graph_event,
        append_tool_call_entry=persist_tool,
        update_live_output=bind_live("update"),
        update_live_thinking=bind_live("update_thinking"),
        update_live_activity=bind_live("update_activity"),
        remove_live_activity=bind_live("remove_activity"),
        publish_live_event=bind_live("publish_event"),
        publish_completion_event=bind_live("publish_completion_event"),
        append_runtime_log=runner._append_runtime_log,
        emit_runtime_event=partial(runner._emit_runtime_event, delivery_chain=delivery_chain)
        if runner._runtime_events_available()
        else None,
        conversation_directory=os.path.dirname(messages_path),
    )
    cancel_event = runner.core.node_cancellations.begin(config_path, turn=(session_id, trace_id))
    if _is_node_stop_requested(config_path):
        cancel_event.set()

    def stop_requested() -> bool:
        return bool(cancel_event.is_set() or _is_node_stop_requested(config_path))

    context["begin_tool_call_cancellation"] = lambda call_id: runner.core.tool_call_cancellations.begin(
        config_path, call_id
    )
    context["end_tool_call_cancellation"] = lambda call_id, event: runner.core.tool_call_cancellations.end(
        config_path, call_id, event
    )

    def handle_runtime_event(payload: dict[str, Any]) -> None:
        if stop_requested():
            raise NodeStopRequested()
        runtime_event_sink.handle(payload)
        if stop_requested():
            raise NodeStopRequested()

    started = time.monotonic()
    started_epoch_ms = int(time.time() * 1000)

    def finish_stop_requested() -> bool:
        if session_claimed:
            if not stop_requested():
                return False
        elif not _finish_node_stop_requested(config_path):
            if not cancel_event.is_set():
                return False
            clear_unscoped_turn(idle=True)
        runner._log_graph_event(
            safe_graph_id,
            "node_stop_completed",
            trace_id=trace_id,
            node_instance_id=entry,
            node_type_id=type_id,
            depth=depth,
            duration_ms=int((time.monotonic() - started) * 1000),
        )
        return True

    return IterationState(
        safe_graph_id=safe_graph_id,
        entry=entry,
        cfg=cfg,
        type_id=type_id,
        config_path=config_path,
        pending_item=pending_item,
        pending_message=pending_message,
        pending_full=pending_full,
        trace_id=trace_id,
        link_id=link_id,
        from_node=from_node,
        from_output_index=from_output_index,
        to_input_index=to_input_index,
        source=source,
        depth=depth,
        visited=visited,
        access_metadata=access_metadata,
        restart_recovery=restart_recovery,
        delivery_chain=delivery_chain,
        session_id=session_id,
        uses_node_goal=uses_node_goal,
        session_claimed=session_claimed,
        memory_path=memory_path,
        messages_path=messages_path,
        context=context,
        live_store=live_store,
        live_key=live_key,
        runtime_event_sink=runtime_event_sink,
        cancel_event=cancel_event,
        started=started,
        started_epoch_ms=started_epoch_ms,
        persist_memory=persist_memory,
        persist_tool=persist_tool,
        clear_unscoped_turn=clear_unscoped_turn,
        stop_requested=stop_requested,
        finish_stop_requested=finish_stop_requested,
        handle_runtime_event=handle_runtime_event,
    )
