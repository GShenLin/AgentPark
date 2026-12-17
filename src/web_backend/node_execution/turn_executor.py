"""Turn execution and error/cancellation handling for node iterations."""
from __future__ import annotations

import json
import os
import time
import traceback
from dataclasses import dataclass
from typing import Any

from src.message_protocol import build_text_envelope, envelope_preview, envelope_text, normalize_envelope
from src.node_storage.node_memory_store import NodeMemoryPersistenceError
from src.node_storage.node_message_delivery import delivery_owns_input_persistence, persist_delivered_message
from src.node_storage.node_mid_turn_inputs import is_direct_user_input
from src.node_storage.node_run_terminal import build_node_run_terminal_event
from src.node_storage.node_session_store import SESSION_NODE_TYPES, record_session_completion
from src.node_storage.state_store import (
    _preview_text,
    _set_node_config_last_message,
    _touch_node_config_last_run_at,
)
from src.peer_network.egress_origin import egress_origin_scope
from src.runtime_cancellation import CancellationRequested
from src.runtime_events.workspace_changes import capture_workspace_snapshot, resolve_local_working_path

from ..group_delivery import GroupNotificationRun
from ..group_task_runtime import extract_group_task_meta
from ..node_request_tracking import record_node_request_completion_or_log
from ..node_runtime_event_sink import NODE_RUNTIME_EVENTS_FILENAME
from ..node_skill_selection import attach_node_skills
from .context_builder import IterationState, NodeStopRequested


@dataclass
class TurnOutcome:
    output_message: dict[str, Any]
    routed_items: list[Any]
    memory_sidecars: list[Any]
    group_notification: GroupNotificationRun | None
    group_reply: str | None
    group_task_meta: dict[str, str] | None = None


def _handle_cancelled(runner: Any, st: IterationState) -> None:
    try:
        st.runtime_event_sink.handle(
            build_node_run_terminal_event(
                trace_id=st.trace_id,
                status="cancelled",
                provider_id=str(st.cfg.get("provider_id") or ""),
                started_epoch_ms=st.started_epoch_ms,
                duration_ms=int((time.monotonic() - st.started) * 1000),
                error="Node run cancelled.",
            )
        )
        st.finish_stop_requested()
    finally:
        st.live_store.clear(st.safe_graph_id, st.live_key)


def _handle_failure(runner: Any, st: IterationState, exc: Exception) -> None:
    if st.finish_stop_requested():
        st.live_store.clear(st.safe_graph_id, st.live_key)
        return
    error_text = f"{type(exc).__name__}: {exc}"
    error_message = f"Error: {error_text}"
    traceback_text = traceback.format_exc()
    st.runtime_event_sink.handle(
        build_node_run_terminal_event(
            trace_id=st.trace_id,
            status="failed",
            provider_id=str(st.cfg.get("provider_id") or ""),
            started_epoch_ms=st.started_epoch_ms,
            duration_ms=int((time.monotonic() - st.started) * 1000),
            error=error_text,
        )
    )
    record_node_request_completion_or_log(
        st.config_path,
        request_id=st.trace_id,
        depth=st.depth,
        role="system",
        message=error_message,
        state="idle",
        log_error=runner._log_graph_event,
        graph_id=st.safe_graph_id,
        node_id=st.entry,
        node_type_id=st.type_id,
    )
    st.clear_unscoped_turn(idle=True)
    _set_node_config_last_message(st.config_path, error_message)
    _touch_node_config_last_run_at(st.config_path)
    error_output = {**build_text_envelope(error_message, role="system"), "trace_id": st.trace_id}
    try:
        st.persist_memory("system", error_output)
        if st.type_id in SESSION_NODE_TYPES:
            record_session_completion(st.config_path, st.session_id)
    except NodeMemoryPersistenceError as memory_error:
        runner._log_memory_persistence_error(
            st.safe_graph_id, st.entry, st.type_id, st.trace_id, st.depth, memory_error
        )
    else:
        runner._schedule_compaction(
            context=st.context,
            config=st.cfg,
            input_message=st.pending_message,
            output_message=error_output,
            log_event=runner._log_graph_event,
        )
    runner._log_graph_event(
        st.safe_graph_id,
        "node_error",
        trace_id=st.trace_id,
        node_instance_id=st.entry,
        node_type_id=st.type_id,
        depth=st.depth,
        link_id=st.link_id or None,
        error=error_text,
        traceback=_preview_text(traceback_text, 4000),
        duration_ms=int((time.monotonic() - st.started) * 1000),
    )
    if st.safe_graph_id.lower() != "companion" and runner._runtime_events_available():
        runner._emit_runtime_event(
            event="WorkFailed",
            graph_id=st.safe_graph_id,
            node_id=st.entry,
            node_type_id=st.type_id,
            trace_id=st.trace_id,
            delivery_chain=st.delivery_chain,
            payload={
                "error": error_text,
                "config_path": st.config_path,
                "runtime_events_path": os.path.join(
                    runner._node_dir(st.safe_graph_id, st.entry), NODE_RUNTIME_EVENTS_FILENAME
                ),
            },
        )
    st.live_store.clear(st.safe_graph_id, st.live_key)


def _complete_restart_recovery(runner: Any, st: IterationState) -> None:
    try:
        cleanup = runner.core.restart_recovery.complete_node_recovery(st.restart_recovery)
        runner._log_graph_event(
            st.safe_graph_id,
            "restart_recovery_completed",
            trace_id=st.trace_id,
            node_instance_id=st.entry,
            node_type_id=st.type_id,
            restart_id=str(st.restart_recovery.get("restart_id") or ""),
            checkpoint_removed=bool(cleanup.get("removed")),
        )
    except Exception as cleanup_error:
        runner._log_graph_event(
            st.safe_graph_id,
            "restart_recovery_cleanup_failed",
            trace_id=st.trace_id,
            node_instance_id=st.entry,
            node_type_id=st.type_id,
            restart_id=str(st.restart_recovery.get("restart_id") or ""),
            error=f"{type(cleanup_error).__name__}: {cleanup_error}",
        )


def _should_capture_workspace_changes(runner: Any, st: IterationState) -> bool:
    if st.safe_graph_id.lower() == "companion" or not runner._runtime_events_available():
        return False
    has_rules = getattr(runner.core.runtime_events, "has_enabled_rules", None)
    if callable(has_rules):
        return bool(has_rules(event="WorkPersisted", graph_id=st.safe_graph_id, node_id=st.entry))
    return True


def execute_node_turn(runner: Any, st: IterationState, nodes_dir: str) -> TurnOutcome | None:
    group_notification: GroupNotificationRun | None = None
    group_task_meta: dict[str, str] | None = None
    restart_recovery_started = False
    group_delivery_error: str | None = None
    group_reply: str | None = None
    try:
        if st.stop_requested():
            raise NodeStopRequested()
        if (
            st.type_id == "agent_node"
            and st.context["access_role"] == "developer"
            and is_direct_user_input(st.pending_item, st.entry, developer_only=True)
        ):
            st.context["attach_requested_skills"] = lambda refs: attach_node_skills(st.config_path, refs)
        if st.source == "group_task":
            group_task_meta = extract_group_task_meta(st.pending_message)
            if group_task_meta is not None:
                st.context["active_group_dispatch_id"] = group_task_meta["dispatch_id"]
                group_tasks_runtime = getattr(runner.core, "group_tasks", None)
                if group_tasks_runtime is not None:
                    group_tasks_runtime.mark_turn_started(
                        st.safe_graph_id,
                        st.entry,
                        group_task_meta["dispatch_id"],
                        member_session_id=st.session_id,
                    )
        if st.source == "group_notice":
            group_notification = GroupNotificationRun(
                config_path=st.config_path,
                node_id=st.entry,
                envelope=st.pending_message,
                group_chat_id=st.pending_item.get("group_chat_id"),
            )
            if not group_notification.events:
                st.clear_unscoped_turn(idle=True)
                return None
            st.pending_message = group_notification.message
            st.context["access_role"] = group_notification.access_role
            st.context["consume_group_followups"] = group_notification.consume_followups
            if group_notification.is_chat:
                st.context["group_chat_id"] = group_notification.group_id
                st.pending_message["id"] = st.trace_id
                st.pending_message["trace_id"] = st.trace_id
                st.pending_item = {**st.pending_item, "payload": st.pending_message}
            st.pending_full = envelope_text(st.pending_message).strip()
            _set_node_config_last_message(st.config_path, st.pending_full)

        commit_started = time.perf_counter()
        if persist_delivered_message(st.config_path, st.pending_item):
            runner._log_graph_event(
                st.safe_graph_id,
                "node_input_committed",
                node_instance_id=st.entry,
                trace_id=st.trace_id,
                message_id=st.pending_message["id"],
                session_id=st.session_id,
                duration_ms=round((time.perf_counter() - commit_started) * 1000, 3),
            )
        st.runtime_event_sink.handle(
            {
                "type": "runtime_notice",
                "source": "node_runtime",
                "stage": "node_run_start",
                "message": json.dumps(
                    {
                        "trace_id": st.trace_id,
                        "status": "running",
                        "input_chars": len(st.pending_full),
                        "started_at_epoch_ms": st.started_epoch_ms,
                    },
                    ensure_ascii=False,
                    sort_keys=True,
                ),
            }
        )
        st.context["stream_callback"] = st.handle_runtime_event
        st.context["cancel_event"] = st.cancel_event
        st.context["cancel_check"] = st.stop_requested
        runner._emit_runtime_event(
            event="OnInput",
            graph_id=st.safe_graph_id,
            node_id=st.entry,
            node_type_id=st.type_id,
            trace_id=st.trace_id,
            delivery_chain=st.delivery_chain,
            payload={
                "message_id": st.pending_message["id"],
                "pending_preview": _preview_text(envelope_preview(st.pending_message), 2000),
                "config_path": st.config_path,
                "working_path": str(st.context.get("working_path") or ""),
            },
        )
        try:
            st.context["runtime_event_context_fragments"] = runner.core.runtime_events.consume_context_fragments(
                graph_id=st.safe_graph_id, node_id=st.entry
            )
        except Exception:
            st.context["runtime_event_context_fragments"] = []
        if st.stop_requested():
            raise NodeStopRequested()
        restart_recovery_started = isinstance(st.restart_recovery, dict)
        st.context["record_agent_preparation"] = st.runtime_event_sink.record_agent_preparation
        if _should_capture_workspace_changes(runner, st):
            local_working_path = resolve_local_working_path(st.context, st.cfg)
            if local_working_path:
                st.workspace_change_snapshot = capture_workspace_snapshot(local_working_path)
        peer_service = getattr(getattr(runner.core, "peer_api", None), "started_service", None)
        with egress_origin_scope(peer_service, f"{st.safe_graph_id}/{st.entry}"):
            routed = runner._run_node_logic_with_routes(
                nodes_dir,
                st.type_id,
                st.pending_message,
                st.context,
                persist_input=st.source != "emit" and not delivery_owns_input_persistence(st.pending_item),
            )
        if st.finish_stop_requested():
            return None
        output_message = normalize_envelope((routed or {}).get("message"), default_role="assistant")
        output_message["trace_id"] = st.trace_id
        group_reply = envelope_text(output_message).strip()
        routed_items = (routed or {}).get("routes") if isinstance(routed, dict) else []
        if not isinstance(routed_items, list):
            routed_items = []
        memory_sidecars = (routed or {}).get("memory_sidecars") if isinstance(routed, dict) else []
        if not isinstance(memory_sidecars, list):
            memory_sidecars = []
        return TurnOutcome(
            output_message=output_message,
            routed_items=routed_items,
            memory_sidecars=memory_sidecars,
            group_notification=group_notification,
            group_reply=group_reply,
            group_task_meta=group_task_meta,
        )
    except CancellationRequested:
        group_delivery_error = "Node run cancelled before completing notification work."
        if group_task_meta is not None:
            group_tasks_runtime = getattr(runner.core, "group_tasks", None)
            if group_tasks_runtime is not None:
                group_tasks_runtime.handle_turn_cancelled(
                    st.safe_graph_id,
                    st.entry,
                    group_task_meta["group_id"],
                    group_task_meta["dispatch_id"],
                    reason="Node run cancelled.",
                )
        _handle_cancelled(runner, st)
        return None
    except Exception as exc:
        group_delivery_error = f"{type(exc).__name__}: {exc}"
        if group_task_meta is not None:
            group_tasks_runtime = getattr(runner.core, "group_tasks", None)
            if group_tasks_runtime is not None:
                group_tasks_runtime.handle_turn_runtime_error(
                    st.safe_graph_id,
                    st.entry,
                    group_task_meta["group_id"],
                    group_task_meta["dispatch_id"],
                    error=group_delivery_error,
                    member_session_id=st.session_id,
                )
        _handle_failure(runner, st, exc)
        return None
    finally:
        if restart_recovery_started:
            _complete_restart_recovery(runner, st)
        st.runtime_event_sink.close()
        runner.core.node_cancellations.end(st.config_path, st.cancel_event)
        if group_notification is not None and (group_delivery_error is not None or group_reply is None):
            group_notification.complete(error=group_delivery_error or "Node run stopped before producing a reply.")
