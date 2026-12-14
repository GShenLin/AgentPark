"""Main normalizer for OpenAI Responses SSE payloads into typed stream events."""
from __future__ import annotations

import json
from typing import Any

from src.providers.model_recovery import model_error_status
from src.providers.openai_responses_reasoning_stream import ReasoningAndRefusalAccumulator
from src.providers.openai_responses_tool_stream import (
    FunctionCallAccumulator,
    int_or_none,
    parse_server_tool_activity,
)
from src.providers.responses_stream_events import (
    ResponsesOutputItemAdded,
    ResponsesOutputItemDone,
    ResponsesOutputTextDelta,
    ResponsesResponseCompleted,
    ResponsesResponseCreated,
    ResponsesResponseIncomplete,
    ResponsesResponseInProgress,
    ResponsesResponseQueued,
    ResponsesStreamEvent,
    ResponsesStreamFailure,
)


class OpenAIResponsesStreamEventNormalizer:
    def __init__(self, *, provider: str = "openai_responses") -> None:
        self.provider = str(provider or "").strip() or "openai_responses"
        self._function_calls = FunctionCallAccumulator(self._failure)
        self._segments = ReasoningAndRefusalAccumulator(provider=self.provider, failure_factory=self._failure)

    def ingest_sse_data(self, data_text: Any) -> list[ResponsesStreamEvent]:
        text = str(data_text or "")
        if not text or text == "[DONE]":
            return []
        try:
            event = json.loads(text)
        except json.JSONDecodeError as exc:
            return [
                self._failure(
                    message=f"Malformed Responses SSE event JSON: {exc}",
                    code="invalid_sse_json",
                    event_type="",
                )
            ]
        return self.ingest_event(event)

    def ingest_event(self, raw_event: Any) -> list[ResponsesStreamEvent]:
        if not isinstance(raw_event, dict):
            return [
                self._failure(
                    message=f"Responses SSE event must decode to an object, got {type(raw_event).__name__}",
                    code="invalid_sse_event",
                    event_type="",
                )
            ]
        raw_type = str(raw_event.get("type") or "").strip()
        event_type = raw_type.lower()
        if event_type == "response.queued":
            return self._response_lifecycle_event(raw_event, raw_type, status="queued")
        if event_type == "response.created":
            response = raw_event.get("response")
            response = response if isinstance(response, dict) else {}
            return [
                ResponsesResponseCreated(
                    response_id=str(response.get("id") or raw_event.get("response_id") or "").strip(),
                    response=dict(response),
                )
            ]
        if event_type == "response.in_progress":
            return self._response_lifecycle_event(raw_event, raw_type, status="in_progress")
        if event_type in {"response.output_item.added", "output_item.added"}:
            return self._output_item_added(raw_event, raw_type)
        if event_type in {"response.output_text.delta", "output_text.delta"}:
            return self._output_text_delta(raw_event, raw_type)
        if event_type in {"response.refusal.delta", "refusal.delta", "response.refusal.done", "refusal.done"}:
            return self._segments.refusal_events(raw_event, raw_type, event_type)
        if "reasoning" in event_type or "thinking" in event_type:
            return self._segments.reasoning_events(raw_event, raw_type, event_type)
        if event_type in {"response.function_call_arguments.delta", "function_call_arguments.delta"}:
            return self._function_calls.arguments_delta(raw_event, raw_type)
        if event_type in {"response.function_call_arguments.done", "function_call_arguments.done"}:
            return self._function_calls.arguments_done(raw_event, raw_type)
        server_tool_event = parse_server_tool_activity(raw_event, event_type)
        if server_tool_event is not None:
            return [server_tool_event]
        if event_type in {"response.output_item.done", "output_item.done"}:
            return self._output_item_done(raw_event, raw_type)
        if event_type in {"response.completed", "response.done"}:
            return self._response_completed(raw_event, raw_type)
        if event_type == "response.incomplete":
            return self._response_incomplete(raw_event, raw_type)
        if event_type in {"response.failed", "response.error", "error"}:
            return [self.provider_failure(raw_event, raw_type)]
        if not event_type and isinstance(raw_event.get("error"), dict):
            return [self.provider_failure(raw_event, "error")]
        return []

    def _response_lifecycle_event(
        self,
        event: dict[str, Any],
        raw_type: str,
        *,
        status: str,
    ) -> list[ResponsesStreamEvent]:
        response = event.get("response")
        if not isinstance(response, dict):
            return [
                self._failure(
                    message=f"Responses {status} event is missing response object",
                    code=f"missing_{status}_response",
                    event_type=raw_type,
                )
            ]
        response_id = str(response.get("id") or event.get("response_id") or "").strip()
        if status == "queued":
            return [ResponsesResponseQueued(response_id=response_id, response=dict(response))]
        return [ResponsesResponseInProgress(response_id=response_id, response=dict(response))]

    def _response_completed(self, raw_event: dict[str, Any], raw_type: str) -> list[ResponsesStreamEvent]:
        response = raw_event.get("response")
        if not isinstance(response, dict):
            return [
                self._failure(
                    message="Responses completed event is missing response object",
                    code="missing_completed_response",
                    event_type=raw_type,
                )
            ]
        status = str(response.get("status") or "").strip().lower()
        if status and status != "completed":
            return [
                self._failure(
                    message=f"Responses completed event carries incompatible response status: {status}",
                    code="invalid_completed_response_status",
                    event_type=raw_type,
                )
            ]
        return [
            ResponsesResponseCompleted(
                response_id=str(response.get("id") or raw_event.get("response_id") or "").strip(),
                response=dict(response),
            )
        ]

    def _response_incomplete(self, raw_event: dict[str, Any], raw_type: str) -> list[ResponsesStreamEvent]:
        response = raw_event.get("response")
        if not isinstance(response, dict):
            return [
                self._failure(
                    message="Responses incomplete event is missing response object",
                    code="missing_incomplete_response",
                    event_type=raw_type,
                )
            ]
        status = str(response.get("status") or "").strip().lower()
        if status and status != "incomplete":
            return [
                self._failure(
                    message=f"Responses incomplete event carries incompatible response status: {status}",
                    code="invalid_incomplete_response_status",
                    event_type=raw_type,
                )
            ]
        incomplete_details = response.get("incomplete_details")
        details = incomplete_details if isinstance(incomplete_details, dict) else {}
        return [
            ResponsesResponseIncomplete(
                response_id=str(response.get("id") or raw_event.get("response_id") or "").strip(),
                reason=str(details.get("reason") or "").strip(),
                response=dict(response),
            )
        ]

    def _output_item_added(self, event: dict[str, Any], raw_type: str) -> list[ResponsesStreamEvent]:
        item = event.get("item")
        if not isinstance(item, dict):
            return [
                self._failure(
                    message="Responses output_item.added event is missing item object",
                    code="missing_output_item",
                    event_type=raw_type,
                )
            ]
        item_type = str(item.get("type") or "").strip().lower()
        item_id = str(item.get("id") or event.get("item_id") or "").strip()
        if item_type == "function_call":
            if not item_id and not str(item.get("call_id") or "").strip():
                return [
                    self._failure(
                        message="Responses function_call output_item.added is missing id or call_id",
                        code="missing_function_call_identity",
                        event_type=raw_type,
                    )
                ]
            failure = self._function_calls.merge_item(item, event=event, require_arguments=False)
            if failure is not None:
                return [failure]
            function_call = self._function_calls.snapshot(
                item_id=item_id, call_id=str(item.get("call_id") or "").strip()
            )
        else:
            function_call = None
        return [
            ResponsesOutputItemAdded(
                item_id=item_id,
                output_index=int_or_none(event.get("output_index")),
                item_type=item_type,
                item=dict(item),
                function_call=function_call,
            )
        ]

    def _output_text_delta(self, event: dict[str, Any], raw_type: str) -> list[ResponsesStreamEvent]:
        delta = event.get("delta")
        if not isinstance(delta, str):
            return [
                self._failure(
                    message="Responses output_text.delta event requires string delta",
                    code="invalid_text_delta",
                    event_type=raw_type,
                )
            ]
        return [
            ResponsesOutputTextDelta(
                delta=delta,
                item_id=str(event.get("item_id") or "").strip(),
                output_index=int_or_none(event.get("output_index")),
                content_index=int_or_none(event.get("content_index")),
            )
        ]

    def _output_item_done(self, event: dict[str, Any], raw_type: str) -> list[ResponsesStreamEvent]:
        item = event.get("item")
        if not isinstance(item, dict):
            return [
                self._failure(
                    message="Responses output_item.done event is missing item object",
                    code="missing_output_item",
                    event_type=raw_type,
                )
            ]
        item_type = str(item.get("type") or "").strip().lower()
        item_id = str(item.get("id") or event.get("item_id") or "").strip()
        if item_type != "function_call":
            events: list[ResponsesStreamEvent] = [
                ResponsesOutputItemDone(
                    item_id=item_id,
                    output_index=int_or_none(event.get("output_index")),
                    item_type=item_type,
                    item=dict(item),
                    function_call=None,
                )
            ]
            if item_type == "reasoning":
                events.extend(self._segments.reasoning_item_done_events(event, raw_type, item))
            return events
        failure = self._function_calls.merge_item(item, event=event, require_arguments=True)
        if failure is not None:
            return [failure]
        function_call = self._function_calls.snapshot(
            item_id=item_id,
            call_id=str(item.get("call_id") or "").strip(),
        )
        if function_call is None:
            return [
                self._failure(
                    message="Responses function_call output_item.done could not resolve a complete function call item",
                    code="incomplete_function_call",
                    event_type=raw_type,
                )
            ]
        return [
            ResponsesOutputItemDone(
                item_id=function_call.id,
                output_index=int_or_none(event.get("output_index")),
                item_type=item_type,
                item=function_call.to_response_item(),
                function_call=function_call,
            )
        ]

    def provider_failure(self, event: dict[str, Any], raw_type: str) -> ResponsesStreamFailure:
        """Decode the same structured failure for SSE, WebSocket and JSON responses."""
        response = event.get("response") if isinstance(event.get("response"), dict) else {}
        error = response.get("error") if isinstance(response.get("error"), dict) else event.get("error")
        error_obj = dict(error) if isinstance(error, dict) else {}
        for key in ("code", "message", "param", "status_code", "status", "http_status", "http_status_code"):
            if key not in error_obj:
                value = event.get(key, response.get(key))
                if value is not None:
                    error_obj[key] = value
        code = str(error_obj.get("code") or error_obj.get("type") or "provider_response_failed").strip()
        error_message = str(error_obj.get("message") or "").strip()
        message = f"{code}: {error_message}" if code and error_message else error_message
        if not message:
            message = json.dumps(error_obj or event, ensure_ascii=False)
        details = {
            key: value
            for key, value in {
                "param": error_obj.get("param", event.get("param")),
                "sequence_number": event.get("sequence_number"),
                "response_id": response.get("id"),
            }.items()
            if value is not None and value != ""
        }
        return self._failure(
            message=message,
            code=code,
            event_type=raw_type,
            status_code=model_error_status({"error": error_obj}),
            details=details,
        )

    def _failure(
        self,
        *,
        message: str,
        code: str,
        event_type: str,
        status_code: int = 0,
        details: dict[str, Any] | None = None,
    ) -> ResponsesStreamFailure:
        return ResponsesStreamFailure(
            message=str(message or "").strip(),
            code=str(code or "responses_stream_error").strip(),
            provider=self.provider,
            event_type=str(event_type or "").strip(),
            status_code=int(status_code or 0),
            details=dict(details) if isinstance(details, dict) else {},
        )
