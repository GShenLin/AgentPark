from __future__ import annotations

from collections.abc import Callable
from functions.console_session_registry import console_session_scope
from src.tool.tool_tasks import tool_task_scope
from src.providers.agent_config import AgentSendContext
from src.providers.agent_invocation import send_agent
from src.providers.network_recovery import NetworkRecoveryNotice, node_network_recovery
from src.providers.provider_runtime_events import emit_provider_runtime_notice
from src.runtime_cancellation import cancel_source_from_agent

from src.node_stream_protocol import build_node_message_delta
from src.node_stream_protocol import build_node_message_done
from src.node_stream_protocol import build_node_thinking_delta


StreamCallback = Callable[[dict], None]


class AgentStreamRuntime:
    def __init__(
        self,
        stream_callback: StreamCallback | None,
        *,
        suppress_callback_errors: bool = False,
        tool_event_callback: StreamCallback | None = None,
    ):
        self.stream_callback = stream_callback if callable(stream_callback) else None
        self.suppress_callback_errors = bool(suppress_callback_errors)
        self.tool_event_callback = tool_event_callback if callable(tool_event_callback) else None
        self.streamed_text = ""
        self.thinking_text = ""
        self.refusal_text = ""
        self.server_tool_calls: dict[str, dict] = {}
        self.runtime_tool_calls: dict[str, dict] = {}
        self.plan_entries: list[dict] = []

    def on_stream_delta(self, delta: object, full_text: object | None = None) -> None:
        delta_text = str(delta or "")
        if full_text is None:
            self.streamed_text = self.streamed_text + delta_text
        else:
            self.streamed_text = str(full_text or "")
        self._emit(build_node_message_delta(delta_text, self.streamed_text))

    def on_thinking_delta(self, delta: object, full_text: object | None = None, provider: object = "") -> None:
        delta_text = str(delta or "")
        if full_text is None:
            self.thinking_text = self.thinking_text + delta_text
        else:
            self.thinking_text = str(full_text or "")
        self._emit(build_node_thinking_delta(delta_text, self.thinking_text, provider=provider))

    def on_tool_event(self, event: object) -> None:
        if isinstance(event, dict):
            event_type = str(event.get("type") or "").strip().lower()
            if event_type == "server_tool_activity":
                call_id = str(event.get("call_id") or "").strip()
                if call_id:
                    self.server_tool_calls[call_id] = {
                        key: value for key, value in event.items() if key not in {"type", "provider"}
                    }
            elif event_type == "response_refusal":
                self.refusal_text = str(event.get("text") or "")
            elif event_type == "plan_update":
                raw_entries = event.get("entries")
                if isinstance(raw_entries, list):
                    self.plan_entries = [dict(item) for item in raw_entries if isinstance(item, dict)]
            elif event_type in {"tool_call_start", "tool_call_end"}:
                call_id = str(event.get("call_id") or "").strip()
                if call_id:
                    current = dict(self.runtime_tool_calls.get(call_id) or {})
                    current.update(
                        {
                            key: value
                            for key, value in event.items()
                            if key not in {"type", "raw_call", "arguments_json", "event_time", "monotonic_ns"}
                        }
                    )
                    current["call_id"] = call_id
                    self.runtime_tool_calls[call_id] = current
            if callable(self.tool_event_callback):
                self.tool_event_callback(dict(event))
            self._emit(self._public_tool_event(event))

    def on_assistant_message_committed(self, event: dict) -> None:
        # Providers begin a fresh text buffer on their next inference request.
        self.streamed_text = ""
        self.thinking_text = ""
        self._emit(event)

    def send(self, agent: object, context: AgentSendContext | None = None) -> object:
        previous_tool_event_callback = getattr(agent, "tool_event_callback", None)
        agent.tool_event_callback = self.on_tool_event
        try:
            config = getattr(agent, "config", {})

            def notice(event: NetworkRecoveryNotice) -> None:
                emit_provider_runtime_notice(
                    self.on_tool_event,
                    provider=getattr(agent, "provider_name", ""),
                    source="network_recovery",
                    stage=event.stage,
                    message=event.message,
                    retry=event.retry,
                )

            with console_session_scope(agent), tool_task_scope(agent), node_network_recovery(
                cancel_source_from_agent(agent), notice,
                retries=config.get("requestMaxRetries", config.get("maxRetries", 1)),
            ):
                return send_agent(agent, context)
        finally:
            agent.tool_event_callback = previous_tool_event_callback

    def emit_done(self, final_text: object, *, structured_result: object = None) -> None:
        text = str(final_text or "")
        if not text and self.refusal_text:
            text = self.refusal_text
        if text and text != self.streamed_text:
            delta_text = text[len(self.streamed_text) :] if text.startswith(self.streamed_text) else text
            self._emit(build_node_message_delta(delta_text, text, force=True))
        result = structured_result if isinstance(structured_result, dict) else {}
        calls = result.get("server_tool_calls")
        if not isinstance(calls, list) or not calls:
            calls = list(self.server_tool_calls.values())
        self._emit(
            build_node_message_done(
                text,
                server_tool_calls=calls,
                citations=result.get("citations"),
                response_metadata=result.get("response_metadata"),
            )
        )

    def attach_runtime_tool_calls(self, structured_result: object) -> object:
        if not self.runtime_tool_calls and not self.plan_entries:
            return structured_result
        result = dict(structured_result) if isinstance(structured_result, dict) else {
            "response": "" if structured_result is None else str(structured_result)
        }
        metadata = dict(result.get("response_metadata") or {})
        if self.runtime_tool_calls:
            metadata["runtime_tool_calls"] = list(self.runtime_tool_calls.values())
        if self.plan_entries:
            metadata["plan_entries"] = [dict(item) for item in self.plan_entries]
        result["response_metadata"] = metadata
        return result

    def _emit(self, payload: dict) -> None:
        if not callable(self.stream_callback):
            return
        try:
            self.stream_callback(dict(payload))
        except Exception:
            if self.suppress_callback_errors:
                return
            raise

    @staticmethod
    def _public_tool_event(event: dict) -> dict:
        payload = dict(event)
        payload.pop("raw_call", None)
        payload.pop("result", None)
        payload.pop("arguments_json", None)
        return payload
