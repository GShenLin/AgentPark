"""Common live projection; native protocol parsing belongs to each adapter."""
from __future__ import annotations

import json
import time

from src.node_stream_protocol import build_node_message_delta, build_node_message_done, build_node_thinking_delta
from src.runtime_context.provider_request_usage import (
    PROVIDER_REQUEST_COMPLETED_STAGE,
    PROVIDER_REQUEST_SUMMARY_STAGE,
)
from .contracts import EventHandler, HarnessResult
from src.assistant_message_stream import AssistantMessageStream


class HarnessEvents:
    def __init__(self, harness_id: str, provider_id: str, callback: EventHandler | None):
        self.harness_id = harness_id
        self.provider_id = provider_id
        self.callback = callback
        self.text = ""
        self.thinking = ""
        self.tools: dict[str, dict] = {}
        self.started: dict[str, float] = {}
        self.usage_info: dict = {}
        self.plan_entries: list[dict] = []
        self._usage_round_index = 0
        self.messages = AssistantMessageStream(self.emit)

    def emit(self, event: dict) -> None:
        if self.callback:
            self.callback(event)

    def text_delta(self, delta: str) -> None:
        self.text += delta
        self.emit(build_node_message_delta(delta, self.text))

    def text_snapshot(self, text: str) -> None:
        self.text = text
        self.emit(build_node_message_delta("", text, force=True))

    def thinking_delta(self, delta: str) -> None:
        self.thinking += delta
        self.emit(build_node_thinking_delta(delta, self.thinking, provider=self.provider_id))

    def reset_stream(self) -> None:
        self.text = ""
        self.thinking = ""

    def tool(
        self,
        *,
        call_id: str,
        name: str,
        phase: str,
        value: object,
        error: bool = False,
        status: str | None = None,
    ) -> None:
        if not call_id:
            raise ValueError("Harness tool event requires a call id.")
        if phase == "running":
            self.started[call_id] = time.monotonic()
            event = {"type": "tool_call_start", "provider": self.harness_id, "call_id": call_id,
                     "name": name, "status": "running", "arguments": value}
        else:
            if call_id not in self.started:
                raise ValueError(f"Harness tool result has no matching call: {call_id}")
            previous = self.tools[call_id]
            result_fields = self._tool_result_fields(value, error=error)
            resolved_status = status if status is not None else ("failed" if error else "completed")
            event = {**previous, "type": "tool_call_end", "status": resolved_status,
                     "duration_ms": round((time.monotonic() - self.started.pop(call_id)) * 1000),
                     **result_fields}
        self.tools[call_id] = event
        self.emit(event)

    @staticmethod
    def _tool_result_fields(value: object, *, error: bool) -> dict:
        preview = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
        fields = {"result_preview": preview[:4000], "result_chars": len(preview),
                  "result_preview_truncated": len(preview) > 4000}
        if error:
            fields["error"] = preview[:4000]
        return fields

    def amend_tool_result(self, call_id: str, *, name: str, arguments: object, value: object) -> None:
        """Include late details in the final summary without delivering completion twice."""
        previous = self.tools[call_id]
        if previous["type"] != "tool_call_end" or previous["status"] not in {"completed", "failed", "cancelled"}:
            raise ValueError(f"Cannot amend an unfinished harness tool: {call_id}")
        self.tools[call_id] = {
            **previous, "name": name, "arguments": arguments,
            **self._tool_result_fields(value, error=previous["status"] == "failed"),
        }

    def plan_update(self, entries: list[dict]) -> None:
        self.plan_entries = [dict(entry) for entry in entries]
        self.emit({"type": "plan_update", "provider": self.harness_id, "entries": self.plan_entries})

    def record_usage(self, usage_info: dict) -> None:
        self.usage_info = dict(usage_info)
        usage = usage_info.get("usage")
        if isinstance(usage, dict) and usage:
            self._usage_round_index += 1
            self.emit({
                "type": "runtime_notice",
                "source": "acp_runtime",
                "stage": PROVIDER_REQUEST_SUMMARY_STAGE,
                "provider": self.provider_id,
                "message": json.dumps({"request_index": self._usage_round_index, "request_api": "acp"}, ensure_ascii=False),
            })
            self.emit({
                "type": "runtime_notice",
                "source": "acp_runtime",
                "stage": PROVIDER_REQUEST_COMPLETED_STAGE,
                "provider": self.provider_id,
                "message": json.dumps(
                    {"request_index": self._usage_round_index, "request_api": "acp", "usage": usage},
                    ensure_ascii=False,
                ),
            })

    def assistant_message(self, message_id: str, text: str) -> None:
        self.messages.commit(text, message_id=message_id)

    def commit_message(
        self,
        text: str,
        *,
        parts: list[dict] | None = None,
        role: str = "assistant",
    ) -> str:
        message_id = self.messages.commit(text, stream_reset=True, parts=parts, role=role)
        if message_id:
            self.text = ""
            self.thinking = ""
        return message_id

    def done(self, text: str, *, message_id: str = "", parts: list[dict] | None = None) -> HarnessResult:
        if not isinstance(text, str):
            raise ValueError("Harness final text must be a string.")
        response_metadata: dict = {
            "harness_id": self.harness_id,
            "runtime_tool_calls": list(self.tools.values()),
        }
        if self.usage_info:
            response_metadata["acp_usage"] = dict(self.usage_info)
        if self.plan_entries:
            response_metadata["acp_plan"] = list(self.plan_entries)
        metadata: dict = {"response_metadata": response_metadata}
        if parts:
            metadata["output_parts"] = list(parts)
        message_id = message_id or self.messages.final_id(text)
        if message_id:
            metadata["assistant_message_id"] = message_id
        self.emit(build_node_message_done(text, **metadata))
        return HarnessResult(text, metadata)
