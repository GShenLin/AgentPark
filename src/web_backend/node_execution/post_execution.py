"""Post-execution persistence, goal checks, and downstream task propagation."""
from __future__ import annotations

import os
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from src.long_term_memory.service import schedule_memory
from src.message_protocol import envelope_preview, envelope_text, normalize_envelope
from src.node_storage.node_memory_store import NodeMemoryPersistenceError
from src.node_storage.node_run_terminal import build_node_run_terminal_event
from src.node_storage.node_session_store import SESSION_NODE_TYPES, record_session_completion
from src.node_storage.node_state_machine import parse_node_state
from src.node_storage.state_store import (
    _complete_node_config_work_with_held_output, _preview_text, _read_json_dict,
    _set_node_config_last_output, _set_node_config_runtime_event, _touch_node_config_last_run_at,
)
from src.runtime_cancellation import CancellationRequested
from src.runtime_events.workspace_changes import diff_workspace_snapshot
from src.work_alert_settings import read_work_alert_settings, resolve_completion_popup_enabled
from src.workspace_git.turn_checkpoint import finalize_turn_checkpoint_after

from ..node_request_tracking import record_node_request_completion_or_log
from ..node_runtime_event_sink import NODE_RUNTIME_EVENTS_FILENAME
from ..route_parser import NodeRouteParser
from .context_builder import IterationState
from .turn_executor import TurnOutcome, complete_codex_restart_recovery, preserve_codex_restart_recovery


def _collect_propagation_tasks(
    runner: Any,
    st: IterationState,
    routed_items: list[Any],
    outgoing: dict[str, list[dict[str, Any]]],
    next_visited: list[str],
) -> list[dict[str, Any]]:
    propagation_tasks: list[dict[str, Any]] = []
    links_by_output_index: dict[int, list[dict[str, Any]]] = {}
    for link in outgoing.get(st.entry, []):
        out_idx = NodeRouteParser.parse_port_index((link or {}).get("from_output_index"))
        links_by_output_index.setdefault(0 if out_idx is None else out_idx, []).append(link)

    for route in routed_items:
        if not isinstance(route, dict):
            continue
        route_output_index = NodeRouteParser.parse_port_index(route.get("output_index"))
        if route_output_index is None:
            route_output_index = 0
        route_payload = normalize_envelope(route.get("payload"), default_role="assistant")
        for link in links_by_output_index.get(route_output_index, []):
            to_input_index = NodeRouteParser.parse_port_index((link or {}).get("to_input_index"))
            if to_input_index is None:
                to_input_index = 0
            to_id = str((link or {}).get("to") or "").strip()
            if not to_id:
                continue
            target_cfg_path = runner._node_config_path(to_id, st.safe_graph_id)
            if not target_cfg_path or not os.path.exists(target_cfg_path):
                runner._log_graph_event(
                    st.safe_graph_id,
                    "propagate_missing_target",
                    trace_id=st.trace_id,
                    from_node=st.entry,
                    to_node=to_id,
                    link_id=str((link or {}).get("id") or "").strip() or None,
                    from_output_index=route_output_index,
                    to_input_index=to_input_index,
                )
                continue
            propagation_tasks.append(
                {
                    "target_graph_id": st.safe_graph_id,
                    "target_cfg_path": target_cfg_path,
                    "to_id": to_id,
                    "from_node": st.entry,
                    "route_output_index": route_output_index,
                    "to_input_index": to_input_index,
                    "next_depth": st.depth + 1,
                    "route_payload": route_payload,
                    "link_id": str((link or {}).get("id") or "").strip(),
                    **st.access_metadata,
                }
            )

    if st.type_id == "event_node":
        event_key = str(st.cfg.get("EventKey") or "").strip()
        if event_key:
            for route in routed_items:
                if isinstance(route, dict):
                    propagation_tasks.extend(
                        runner._collect_event_dispatch_tasks(
                            source_graph_id=st.safe_graph_id,
                            source_node_id=st.entry,
                            event_key=event_key,
                            route_payload=normalize_envelope(route.get("payload"), default_role="assistant"),
                            trace_id=st.trace_id,
                            next_visited=next_visited,
                        )
                    )
    for task in propagation_tasks:
        task.update(st.access_metadata)
        if st.delivery_chain:
            task["runtime_event_delivery_chain"] = st.delivery_chain
    return propagation_tasks


def _dispatch_propagation_tasks(
    runner: Any,
    st: IterationState,
    propagation_tasks: list[dict[str, Any]],
    next_visited: list[str],
    wake_event: Any,
) -> None:
    if not propagation_tasks:
        _complete_node_config_work_with_held_output(st.config_path, {})
        return

    final_state, held_count = _complete_node_config_work_with_held_output(
        st.config_path,
        {
            "trace_id": st.trace_id,
            "from_node": st.entry,
            "next_visited": next_visited,
            "tasks": propagation_tasks,
        },
    )
    if final_state == "stop":
        runner._set_node_config_last_message(
            st.config_path, f"Paused. {held_count} completed output(s) waiting to send."
        )
        runner._log_graph_event(
            st.safe_graph_id,
            "propagation_paused",
            trace_id=st.trace_id,
            node_instance_id=st.entry,
            node_type_id=st.type_id,
            depth=st.depth,
            held_output_count=held_count,
            held_task_count=len(propagation_tasks),
        )
        return

    worker_count = min(8, len(propagation_tasks))
    if worker_count <= 1:
        for task in propagation_tasks:
            runner._enqueue_graph_task(task, st.safe_graph_id, st.entry, st.trace_id, next_visited, wake_event)
    else:
        with ThreadPoolExecutor(max_workers=worker_count) as executor:
            futures = [
                executor.submit(
                    runner._enqueue_graph_task,
                    task,
                    st.safe_graph_id,
                    st.entry,
                    st.trace_id,
                    next_visited,
                    wake_event,
                )
                for task in propagation_tasks
            ]
            for future in futures:
                try:
                    future.result()
                except Exception as exc:
                    runner._log_graph_event(
                        st.safe_graph_id,
                        "propagate_enqueue_error",
                        trace_id=st.trace_id,
                        from_node=st.entry,
                        error=str(exc),
                    )
    wake_event.set()


def finalize_node_turn(
    runner: Any,
    st: IterationState,
    outcome: TurnOutcome,
    outgoing: dict[str, list[dict[str, Any]]],
    wake_event: Any,
) -> None:
    if st.finish_stop_requested():
        if outcome.deferred_codex_restart_recovery:
            preserve_codex_restart_recovery(runner, st, CancellationRequested("Node run cancelled before reply persistence."))
        if outcome.group_notification is not None:
            outcome.group_notification.complete(error="Node run cancelled before reply persistence.")
        if outcome.group_task_meta is not None:
            group_tasks_runtime = getattr(runner.core, "group_tasks", None)
            if group_tasks_runtime is not None:
                group_tasks_runtime.handle_turn_cancelled(
                    st.safe_graph_id,
                    st.entry,
                    outcome.group_task_meta["group_id"],
                    outcome.group_task_meta["dispatch_id"],
                    reason="Node run cancelled before reply persistence.",
                )
        st.live_store.clear(st.safe_graph_id, st.live_key)
        return

    output_message = outcome.output_message
    turn_checkpoint = finalize_turn_checkpoint_after(st, output_message)
    output_full = envelope_text(output_message).strip()
    final_message = output_full or st.pending_full or envelope_preview(output_message) or envelope_preview(st.pending_message)
    codex_recovery_finalized = False
    completion_cursor = None
    try:
        record_node_request_completion_or_log(
            st.config_path, request_id=st.trace_id, depth=st.depth, role="assistant",
            message=final_message, state="idle", log_error=runner._log_graph_event,
            graph_id=st.safe_graph_id, node_id=st.entry, node_type_id=st.type_id,
        )
        st.clear_unscoped_turn()
        _set_node_config_runtime_event(st.config_path, None)
        _set_node_config_last_output(st.config_path, final_message, output_message)
        if output_message.get("id") not in st.runtime_event_sink.committed_assistant_ids:
            st.persist_memory("assistant", output_message)
        for sidecar in outcome.memory_sidecars:
            metadata_message = normalize_envelope(sidecar, default_role="metadata")
            metadata_message["trace_id"] = st.trace_id
            st.persist_memory("metadata", metadata_message)
        if st.type_id in SESSION_NODE_TYPES:
            completion_cursor = record_session_completion(st.config_path, st.session_id)
    except NodeMemoryPersistenceError as memory_error:
        if outcome.deferred_codex_restart_recovery and not codex_recovery_finalized:
            codex_recovery_finalized = True
            preserve_codex_restart_recovery(runner, st, memory_error)
        runner._log_memory_persistence_error(
            st.safe_graph_id, st.entry, st.type_id, st.trace_id, st.depth, memory_error
        )
        if outcome.group_notification is not None:
            outcome.group_notification.complete(error=f"Reply persistence failed: {memory_error}")
        if outcome.group_task_meta is not None:
            group_tasks_runtime = getattr(runner.core, "group_tasks", None)
            if group_tasks_runtime is not None:
                group_tasks_runtime.handle_turn_runtime_error(
                    st.safe_graph_id, st.entry, outcome.group_task_meta["group_id"],
                    outcome.group_task_meta["dispatch_id"], error=f"Reply persistence failed: {memory_error}",
                    member_session_id=st.session_id,
                )
        st.live_store.clear(st.safe_graph_id, st.live_key)
        raise
    except Exception as post_error:
        if outcome.deferred_codex_restart_recovery and not codex_recovery_finalized:
            codex_recovery_finalized = True
            preserve_codex_restart_recovery(runner, st, post_error)
        raise

    if outcome.deferred_codex_restart_recovery and not codex_recovery_finalized:
        codex_recovery_finalized = True
        complete_codex_restart_recovery(runner, st)

    if outcome.group_notification is not None:
        outcome.group_notification.complete(reply=output_full)

    duration_ms = int((time.monotonic() - st.started) * 1000)
    output_chars = max(len(output_full), int(st.runtime_event_sink.stream_output_chars or 0))
    st.runtime_event_sink.handle(
        build_node_run_terminal_event(
            trace_id=st.trace_id,
            status="completed",
            provider_id=str(st.cfg.get("provider_id") or ""),
            started_epoch_ms=st.started_epoch_ms,
            duration_ms=duration_ms,
            output_chars=output_chars,
            persisted_message_chars=len(final_message),
            stream_output_chars=int(st.runtime_event_sink.stream_output_chars or 0),
            thinking_output_chars=int(st.runtime_event_sink.stream_thinking_chars or 0),
        )
    )
    _touch_node_config_last_run_at(st.config_path)
    session_dir = os.path.dirname(st.messages_path)
    if st.safe_graph_id.lower() != "companion" and runner._runtime_events_available():
        source_node_dir = runner._node_dir(st.safe_graph_id, st.entry)
        work_payload: dict[str, Any] = {
            "message_id": output_message["id"],
            "session_id": st.session_id,
            "final_message_preview": _preview_text(final_message, 2000),
            "node_dir": source_node_dir,
            "messages_path": st.messages_path,
            "runtime_events_path": os.path.join(session_dir, NODE_RUNTIME_EVENTS_FILENAME),
            "user_context_path": os.path.join(source_node_dir, "User.md"),
            "long_term_memory_path": os.path.join(session_dir, "long_term_memory", "state.sqlite3"),
            "has_file_changes": False,
            "changed_files_count": 0,
            "changed_files": [],
        }
        if st.workspace_change_snapshot is not None:
            work_payload.update(diff_workspace_snapshot(st.workspace_change_snapshot).to_payload_fields())
        if turn_checkpoint is not None:
            work_payload["checkpoint_id"] = turn_checkpoint.checkpoint_id
        runner._emit_runtime_event(
            event="WorkPersisted",
            graph_id=st.safe_graph_id,
            node_id=st.entry,
            node_type_id=st.type_id,
            trace_id=st.trace_id,
            delivery_chain=st.delivery_chain,
            payload=work_payload,
        )
    latest_cfg = _read_json_dict(st.config_path) if os.path.exists(st.config_path) else st.cfg
    if outcome.group_notification is None or not outcome.group_notification.is_chat:
        work_alert_settings = read_work_alert_settings()
        runner._log_graph_event(
            st.safe_graph_id,
            "work_persisted_alert",
            alert_id=f"work-persisted:{st.safe_graph_id}:{st.entry}:{st.session_id}:{st.trace_id}",
            trace_id=st.trace_id,
            node_instance_id=st.entry,
            session_id=st.session_id,
            completion_cursor=completion_cursor,
            completion_sound_mode=work_alert_settings["completionSound"],
            completion_popup_enabled=resolve_completion_popup_enabled(latest_cfg, settings=work_alert_settings),
            node_type_id=st.type_id,
            node_name=str(latest_cfg.get("DisplayName") or st.cfg.get("DisplayName") or st.entry).strip() or st.entry,
            title="Node work persisted",
            message=_preview_text(final_message, 1000),
            duration_ms=duration_ms,
        )
    runner._schedule_temporary_receiver_cleanup(
        graph_id=st.safe_graph_id,
        node_id=st.entry,
        cfg=latest_cfg,
    )
    st.live_store.publish_completion_event(
        st.safe_graph_id,
        st.live_key,
        "node_output",
        {"type": "node_output", "duration_ms": duration_ms, "text": final_message},
        trace_id=st.trace_id,
    )
    schedule_memory(session_dir, st.safe_graph_id, st.entry, str(st.cfg.get("provider_id") or ""))
    runner._schedule_compaction(
        context=st.context,
        config=st.cfg,
        input_message=st.pending_message,
        output_message=output_message,
        log_event=runner._log_graph_event,
    )
    skip_propagation = runner._should_skip_propagation(output_message)
    runner._log_graph_event(
        st.safe_graph_id,
        "node_output",
        trace_id=st.trace_id,
        node_instance_id=st.entry,
        node_type_id=st.type_id,
        depth=st.depth,
        link_id=st.link_id or None,
        duration_ms=duration_ms,
        output_preview=_preview_text(envelope_preview(output_message)),
        skip_propagation=skip_propagation,
    )
    paused_before_goal = parse_node_state(_read_json_dict(st.config_path).get("state")) == "stop"
    goal_result = (
        {"active": False, "should_continue": False, "paused": True}
        if paused_before_goal or not st.uses_node_goal
        else runner._evaluate_node_goal_after_persist(
            graph_id=st.safe_graph_id,
            node_id=st.entry,
            node_type_id=st.type_id,
            config_path=st.config_path,
            config=st.cfg,
            input_message=st.pending_message,
            output_message=output_message,
            trace_id=st.trace_id,
            depth=st.depth,
            wake_event=wake_event,
            session_id=st.session_id,
            delivery_chain=st.delivery_chain,
        )
    )
    if isinstance(goal_result, dict) and goal_result.get("should_continue"):
        _complete_node_config_work_with_held_output(st.config_path, {})
        runner._log_graph_event(
            st.safe_graph_id,
            "propagate_skipped",
            trace_id=st.trace_id,
            node_instance_id=st.entry,
            node_type_id=st.type_id,
            depth=st.depth,
            reason="goal_continuation",
        )
        return
    if skip_propagation:
        _complete_node_config_work_with_held_output(st.config_path, {})
        runner._log_graph_event(
            st.safe_graph_id,
            "propagate_skipped",
            trace_id=st.trace_id,
            node_instance_id=st.entry,
            node_type_id=st.type_id,
            depth=st.depth,
            reason="tool_call_or_empty",
        )
        return

    next_visited = st.visited[-50:] + [st.entry]
    propagation_tasks = _collect_propagation_tasks(runner, st, outcome.routed_items, outgoing, next_visited)
    _dispatch_propagation_tasks(runner, st, propagation_tasks, next_visited, wake_event)
