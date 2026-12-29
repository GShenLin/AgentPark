"""Core NodeRuntimeEventSink dispatcher."""
from __future__ import annotations

from dataclasses import dataclass, field

from src.media_stream_protocol import AUDIO_STREAM_EVENT_TYPES, normalize_audio_stream_event
from src.node_storage.runtime_event_store import normalize_runtime_event
from src.node_storage.state_store import (
    _preview_text,
    _set_node_config_last_message,
    _set_node_config_runtime_event,
)
from src.node_stream_protocol import (
    NODE_MESSAGE_DELTA,
    NODE_MESSAGE_DONE,
    NODE_RESPONSE_STARTED,
    NODE_THINKING_DELTA,
    build_node_response_started,
    normalize_node_message_event,
)
from src.runtime_context.provider_request_usage import PROVIDER_REQUEST_COMPLETED_STAGE, PROVIDER_REQUEST_SUMMARY_STAGE

from ..delayed_live_activity import DelayedLiveActivityGate
from ..node_board_view import build_board_provider_summary
from .formatters import advance_stream_chars, looks_like_network_error, parse_provider_request_summary
from .log_writer import (
    append_node_runtime_event_record,
    append_node_runtime_log,
    emit_sink_runtime_event,
    node_runtime_events_path,
)
from .protocols import (
    AppendRuntimeLog,
    AppendToolCallEntry,
    LogGraphEvent,
    PublishCompletionEvent,
    PublishLiveEvent,
    RemoveLiveActivity,
    RuntimeEventEmit,
    UpdateLiveActivity,
    UpdateLiveOutput,
    UpdateLiveThinking,
)
from .tool_activity import handle_server_tool_activity, handle_tool_call_event


RETRY_BLOCK_ID = "network_retry:current"


@dataclass
class NodeRuntimeEventSink:
    graph_id: str
    node_id: str
    node_type_id: str
    config_path: str
    trace_id: str
    depth: int
    stream_last_text: str
    log_graph_event: LogGraphEvent
    append_tool_call_entry: AppendToolCallEntry
    update_live_output: UpdateLiveOutput | None = None
    update_live_thinking: UpdateLiveThinking | None = None
    update_live_activity: UpdateLiveActivity | None = None
    remove_live_activity: RemoveLiveActivity | None = None
    publish_live_event: PublishLiveEvent | None = None
    publish_completion_event: PublishCompletionEvent | None = None
    append_runtime_log: AppendRuntimeLog | None = None
    emit_runtime_event: RuntimeEventEmit | None = None
    active_tool_calls: dict[str, dict] | None = None
    completed_server_tool_calls: set[str] | None = None
    tool_live_activity_gate: DelayedLiveActivityGate | None = None
    stream_output_chars: int = 0
    stream_thinking_chars: int = 0
    stream_thinking_text: str = ""
    response_id: str = ""
    committed_assistant_ids: set[str] = field(default_factory=set)
    conversation_directory: str = ""
    first_output_recorded: bool = False
    retry_visible: bool = False

    def record_agent_preparation(self, durations_ms: dict[str, float]) -> None:
        append_node_runtime_event_record(self, "agent_preparation", {"durations_ms": durations_ms})

    def __post_init__(self) -> None:
        if self.tool_live_activity_gate is None:
            self.tool_live_activity_gate = DelayedLiveActivityGate(delay_seconds=1.0)

    def close(self) -> None:
        self._clear_retry()
        if self.tool_live_activity_gate is not None:
            self.tool_live_activity_gate.close()

    def handle(self, event: object):
        if not isinstance(event, dict):
            raise ValueError("node runtime event must be an object")

        event_type = str(event.get("type") or "").strip().lower()
        if event_type == "node_assistant_message_committed":
            message_id = event.get("message_id")
            if not isinstance(message_id, str) or not message_id:
                raise ValueError("Committed assistant message requires message_id.")
            if (event.get("role") or "assistant") == "assistant":
                self.committed_assistant_ids.add(message_id)
            if event.get("stream_reset") is True:
                self.stream_last_text = ""
                self.stream_thinking_text = ""
            append_node_runtime_event_record(self, event_type, event)
            if callable(self.publish_live_event):
                self.publish_live_event(self.graph_id, self.node_id, event_type, event, trace_id=self.trace_id)
            return None
        if event_type == NODE_RESPONSE_STARTED:
            started_event = build_node_response_started(
                event.get("input_message_ids"), input_trace_id=str(event.get("input_trace_id") or "")
            )
            self._clear_retry()
            self.response_id = started_event["input_message_ids"][-1]
            append_node_runtime_event_record(self, event_type, started_event)
            if callable(self.publish_live_event):
                self.publish_live_event(self.graph_id, self.node_id, event_type, started_event, trace_id=self.trace_id)
            return None
        if event_type == NODE_MESSAGE_DELTA:
            normalized = normalize_node_message_event(event)
            custom_event = event.get("event")
            return self._handle_delta(normalized, custom_event=custom_event if isinstance(custom_event, dict) else None)
        if event_type == NODE_THINKING_DELTA:
            return self._handle_thinking_delta(event)
        if event_type == NODE_MESSAGE_DONE:
            return self._handle_done(normalize_node_message_event(event))
        if event_type == "runtime_notice":
            return self._handle_runtime_notice(normalize_runtime_event(event))
        if event_type in {"tool_call_start", "tool_call_end"}:
            normalized = normalize_runtime_event(event)
            return handle_tool_call_event(self, normalized, str(normalized.get("type") or event_type))
        if event_type == "server_tool_activity":
            return handle_server_tool_activity(self, normalize_runtime_event(event))
        if event_type == "subagent_activity":
            return self._handle_subagent_activity(event)
        if event_type == "plan_update":
            return self._handle_plan_update(event)
        if event_type == "response_refusal":
            return self._handle_response_refusal(event)
        if event_type in AUDIO_STREAM_EVENT_TYPES:
            normalized = normalize_audio_stream_event(event)
            if callable(self.publish_live_event):
                self.publish_live_event(self.graph_id, self.node_id, event_type, normalized, trace_id=self.trace_id)
            return None
        raise ValueError(f"unsupported node runtime event type: {event_type or '<empty>'}")

    def _handle_delta(self, event: dict, *, custom_event: dict | None = None) -> None:
        self._clear_retry()
        text = str(event.get("text") or "")
        self.stream_output_chars = advance_stream_chars(
            current_total=self.stream_output_chars,
            previous_text=self.stream_last_text,
            next_text=text,
            delta=event.get("delta"),
        )
        if text != self.stream_last_text:
            self.stream_last_text = text
            if not self.first_output_recorded and text.strip():
                self.first_output_recorded = True
                append_node_runtime_event_record(self, "node_first_output_delta", {})
            if callable(self.update_live_output):
                self.update_live_output(
                    self.graph_id, self.node_id, text, trace_id=self.trace_id, delta=str(event.get("delta") or "")
                )
        if custom_event:
            live_event_type = str(custom_event.get("type") or "").strip().lower()
            if live_event_type and callable(self.publish_live_event):
                self.publish_live_event(
                    self.graph_id, self.node_id, live_event_type, custom_event, trace_id=self.trace_id
                )

    def _handle_thinking_delta(self, event: dict) -> None:
        self._clear_retry()
        text = str(event.get("text") or "")
        self.stream_thinking_chars = advance_stream_chars(
            current_total=self.stream_thinking_chars,
            previous_text=self.stream_thinking_text,
            next_text=text,
            delta=event.get("delta"),
        )
        self.stream_thinking_text = text
        if callable(self.update_live_thinking):
            self.update_live_thinking(
                self.graph_id,
                self.node_id,
                text,
                trace_id=self.trace_id,
                event=event,
                delta=str(event.get("delta") or ""),
            )

    def _handle_done(self, event: dict) -> None:
        self.close()
        text = str(event.get("text") or "")
        if text:
            _set_node_config_last_message(self.config_path, text)
            self.stream_last_text = text
        compact_event = {
            "type": "node_message_done",
            "trace_id": str(event.get("trace_id") or self.trace_id or ""),
            "text_preview": _preview_text(text, 4000),
            "text_chars": len(text),
            "metadata_keys": sorted(str(key) for key in (event.get("metadata") or {}).keys())
            if isinstance(event.get("metadata"), dict)
            else [],
        }
        append_node_runtime_event_record(self, "node_message_done", compact_event)
        completion_event = {
            "type": "node_message_done",
            "text": text,
            "trace_id": str(event.get("trace_id") or self.trace_id or ""),
        }
        publisher = self.publish_completion_event if callable(self.publish_completion_event) else self.publish_live_event
        if callable(publisher):
            publisher(self.graph_id, self.node_id, "node_message_done", completion_event, trace_id=self.trace_id)
        append_node_runtime_log(
            self,
            "node_message_done",
            phase="done",
            message=_preview_text(text, 1000),
            output_preview=_preview_text(text, 4000),
            output_chars=len(text),
        )
        self.log_graph_event(
            self.graph_id,
            "node_message_done",
            trace_id=self.trace_id,
            node_instance_id=self.node_id,
            node_type_id=self.node_type_id,
            depth=self.depth,
            output_preview=_preview_text(text),
        )

    def _clear_retry(self) -> None:
        if self.retry_visible and self.remove_live_activity is not None:
            self.remove_live_activity(self.graph_id, self.node_id, RETRY_BLOCK_ID, trace_id=self.trace_id)
        self.retry_visible = False

    def _handle_runtime_notice(self, event: dict) -> None:
        if "retry" in event and self.response_id and self.update_live_activity is not None:
            block = {"id": RETRY_BLOCK_ID, "type": "network_retry", "label": event["message"], "status": "in_progress",
                     "response_id": self.response_id, "details": event["retry"]}
            self.update_live_activity(self.graph_id, self.node_id, block, trace_id=self.trace_id, event=event)
            self.retry_visible = True
        elif event.get("stage") in {"network_reconnected", "network_reconnecting", PROVIDER_REQUEST_COMPLETED_STAGE}:
            self._clear_retry()
        _set_node_config_runtime_event(self.config_path, event)
        append_node_runtime_event_record(self, "runtime_notice", event)
        message = _preview_text(str(event.get("message") or ""), 1000)
        append_node_runtime_log(
            self,
            "runtime_notice",
            phase=str(event.get("stage") or "").strip() or None,
            message=message,
            source=str(event.get("source") or "").strip() or None,
            stage=str(event.get("stage") or "").strip() or None,
            tool_name=str(event.get("name") or "").strip() or None,
            call_id=str(event.get("call_id") or "").strip() or None,
            provider=str(event.get("provider") or "").strip() or None,
        )
        graph_event_fields = {
            "trace_id": self.trace_id,
            "node_instance_id": self.node_id,
            "node_type_id": self.node_type_id,
            "depth": self.depth,
            "source": str(event.get("source") or "").strip() or None,
            "stage": str(event.get("stage") or "").strip() or None,
            "message": str(event.get("message") or "") if event.get("source") == "user_interaction" else message,
            "tool_name": str(event.get("name") or "").strip() or None,
            "call_id": str(event.get("call_id") or "").strip() or None,
            "provider": str(event.get("provider") or "").strip() or None,
        }
        if str(event.get("stage") or "").strip() == PROVIDER_REQUEST_SUMMARY_STAGE:
            provider_summary = parse_provider_request_summary(event.get("message"))
            if provider_summary is not None:
                graph_event_fields["provider_request_summary"] = build_board_provider_summary(provider_summary)
        self.log_graph_event(self.graph_id, "runtime_notice", **graph_event_fields)
        emit_sink_runtime_event(self, "RuntimeNotice", event)
        if looks_like_network_error(event):
            emit_sink_runtime_event(self, "NetError", event)

    def _handle_plan_update(self, event: dict) -> None:
        raw_entries = event.get("entries")
        entries = [dict(item) for item in raw_entries if isinstance(item, dict)] if isinstance(raw_entries, list) else []
        statuses = {str(item.get("status") or "pending").strip() for item in entries}
        if entries and statuses == {"completed"}:
            status = "completed"
        elif "in_progress" in statuses or "completed" in statuses:
            status = "in_progress"
        else:
            status = "pending"
        block = {
            "id": "plan:current",
            "type": "plan",
            "label": "Plan",
            "status": status,
            "provider": str(event.get("provider") or "").strip(),
            "details": {"entries": entries},
        }
        if self.response_id:
            block["response_id"] = self.response_id
        if callable(self.update_live_activity):
            self.update_live_activity(self.graph_id, self.node_id, block, trace_id=self.trace_id, event=event)
        append_node_runtime_event_record(self, "plan_update", {"type": "plan_update", "entries": entries})
        if callable(self.publish_live_event):
            self.publish_live_event(self.graph_id, self.node_id, "plan_update", event, trace_id=self.trace_id)

    def _handle_response_refusal(self, event: dict) -> None:
        text = str(event.get("text") or "")
        item_id = str(event.get("item_id") or "refusal").strip() or "refusal"
        status = str(event.get("status") or "in_progress").strip().lower() or "in_progress"
        if callable(self.update_live_activity):
            self.update_live_activity(
                self.graph_id,
                self.node_id,
                {
                    "id": f"refusal:{item_id}",
                    "type": "refusal",
                    "label": "Refusal",
                    "status": status,
                    "text": text,
                    "provider": str(event.get("provider") or "").strip(),
                },
                trace_id=self.trace_id,
                event=event,
            )
        if callable(self.publish_live_event):
            self.publish_live_event(self.graph_id, self.node_id, "response_refusal", event, trace_id=self.trace_id)

    def _handle_subagent_activity(self, event: dict) -> None:
        sid = str(event.get("subagent_id") or "").strip() or "subagent"
        agent_status = str(event.get("agent_status") or "running").strip().lower() or "running"
        label = str(event.get("role") or event.get("role_name") or sid).strip() or sid
        block = {
            "id": f"subagent:{sid}",
            "type": "subagent_activity",
            "label": label,
            "status": "in_progress" if agent_status in {"queued", "running"} else agent_status,
            "details": dict(event),
        }
        if self.response_id:
            block["response_id"] = self.response_id
        if callable(self.update_live_activity):
            self.update_live_activity(self.graph_id, self.node_id, block, trace_id=self.trace_id, event=event)
        append_node_runtime_event_record(self, "subagent_activity", dict(event))
        if callable(self.publish_live_event):
            self.publish_live_event(self.graph_id, self.node_id, "subagent_activity", dict(event), trace_id=self.trace_id)

    def _node_runtime_events_path(self) -> str:
        return node_runtime_events_path(self)
