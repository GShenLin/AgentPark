"""Project native Agent events to ACP while preserving message and tool boundaries."""
from __future__ import annotations

from collections.abc import Callable
import json
from threading import RLock
import uuid

from src.harness.acp_content import build_acp_prompt_blocks
from src.message_protocol import build_text_part, envelope_text
from src.tool.tool_execution_result import TERMINAL_ERROR_STATUSES
from src.tool.tool_call_protocol import ToolCallEnvelope


_TOOL_KINDS = {
    "read_file": "read", "write_file": "edit", "apply_patch": "edit", "edit_file": "edit",
    "rg_search_text": "search", "rg_list_files": "search", "web_search": "search",
    "execute_console_command": "execute", "workspace_exec": "execute",
    "fetch_url": "fetch", "delete_file": "delete", "move_file": "move",
    "acp_read_text_file": "read", "acp_write_text_file": "edit", "acp_run_terminal": "execute",
}


class TurnEvents:
    def __init__(self, emit: Callable[[dict], None], record_tool: Callable[[dict], None]):
        self.emit = emit
        self.record_tool = record_tool
        self.lock = RLock()
        self.message_id = uuid.uuid4().hex
        self.streamed = ""
        self.refusal = ""
        self.tools: dict[str, dict] = {}
        self.finished: set[str] = set()
        self.stop_reason = "end_turn"

    def _chunk(self, content: dict, *, thought: bool = False) -> None:
        self.emit({
            "sessionUpdate": "agent_thought_chunk" if thought else "agent_message_chunk",
            "messageId": self.message_id, "content": content,
        })

    def _text(self, text: str) -> None:
        if text:
            self._chunk(build_text_part(text))
            self.streamed += text

    def _complete_text(self, text: str) -> None:
        if text and self.streamed.strip() != text.strip():
            if text.startswith(self.streamed):
                self._text(text[len(self.streamed):])
            else:
                # A provider can return a separate final message after streaming progress.
                self.message_id = uuid.uuid4().hex
                self.streamed = ""
                self._text(text)

    def handle(self, event: dict) -> None:
        with self.lock:
            kind = event["type"]
            if kind == "node_message_delta":
                # Native force snapshots include paths for binary response parts.
                # Project those parts from display_message on completion instead.
                if not event.get("force"):
                    self._text(event["delta"])
            elif kind == "node_thinking_delta" and event["delta"]:
                self._chunk(build_text_part(event["delta"]), thought=True)
            elif kind == "node_assistant_message_committed":
                self._complete_text(event["text"])
                self.message_id = uuid.uuid4().hex
                self.streamed = ""
            elif kind == "response_refusal":
                self.refusal = event["text"]
                self.stop_reason = "refusal"
            elif kind == "node_message_done":
                for call in event.get("server_tool_calls", []):
                    self._server_tool(call)
                response = event.get("response_metadata", {}).get("response", {})
                if (response.get("incomplete_details") or {}).get("reason") == "max_output_tokens":
                    self.stop_reason = "max_tokens"
            elif kind == "tool_call_start":
                self._start(event, "pending")
            elif kind == "tool_call_end":
                self._end(event)
            elif kind == "server_tool_activity":
                self._server_tool(event)
            elif kind == "plan_update":
                self.emit({"sessionUpdate": "plan", "entries": event["entries"]})
            elif kind == "runtime_notice" and event.get("stage") == "user_tip":
                tip = json.loads(event["message"])
                self.emit({"sessionUpdate": "agent_message_chunk", "messageId": tip["tip_id"],
                           "content": build_text_part(f'{tip["title"]}\n{tip["message"]}')})

    def _start(self, event: dict, status: str) -> None:
        call_id, name = event["call_id"], event["name"]
        if call_id in self.tools:
            raise ValueError(f"Duplicate active tool call: {call_id}")
        self.tools[call_id] = event
        self.emit({
            "sessionUpdate": "tool_call", "toolCallId": call_id, "name": name,
            "title": name, "kind": _TOOL_KINDS.get(name, "other"),
            "status": status, "rawInput": event.get("arguments"),
            "capabilities": {"cancel": {}},
        })

    def authorized(self, call: ToolCallEnvelope) -> None:
        with self.lock:
            self.emit({"sessionUpdate": "tool_call_update", "toolCallId": call.call_id, "status": "in_progress"})

    def _end(self, event: dict) -> None:
        call_id = event["call_id"]
        status = event["status"]
        failed = status in TERMINAL_ERROR_STATUSES or status in ("cancelled", "incomplete")
        state = "failed" if failed else ("in_progress" if status == "running" else "completed")
        update = {"sessionUpdate": "tool_call_update", "toolCallId": call_id, "status": state}
        text = event.get("error") or event.get("result_preview")
        if text:
            if event.get("result_preview_truncated") and not event.get("error"):
                text += "…"
            update["content"] = [{"type": "content", "content": build_text_part(text)}]
        if event.get("details") is not None:
            update["rawOutput"] = event["details"]
        if state != "in_progress":
            self.record_tool({**self.tools.pop(call_id), **event})
            self.finished.add(call_id)
        self.emit(update)

    def _server_tool(self, event: dict) -> None:
        call_id, status = event["call_id"], event["status"]
        if call_id in self.finished:
            return
        if call_id not in self.tools:
            self._start({"name": event["tool_type"], "call_id": call_id, "arguments": event.get("action")},
                        "pending" if status == "queued" else "in_progress")
        if status in ("completed", "failed", "cancelled", "incomplete"):
            self._end(event)

    def finish(self, message: dict) -> None:
        with self.lock:
            if self.tools:
                raise RuntimeError(f"Agent returned with unfinished tools: {', '.join(self.tools)}")
            parts = message["parts"]
            text_parts = [p for p in parts if p["type"] != "resource"]
            self._complete_text((envelope_text({"parts": text_parts}) if text_parts else "") or self.refusal)
            resources = [p for p in parts if p["type"] == "resource"]
            if resources:
                for block in build_acp_prompt_blocks("", {"parts": resources}):
                    self._chunk(block)

    def abort(self, message: str) -> None:
        with self.lock:
            for call_id in list(self.tools):
                self._end({"call_id": call_id, "status": "failed", "error": message})


def usage_from_sidecars(sidecars: list[dict]) -> dict:
    for entry in sidecars:
        for part in entry["parts"]:
            if part["type"] != "structured" or part["data"].get("scope") != "agent_run":
                continue
            totals = part["data"]["provider_requests"]["totals"]
            mapping = {
                "actual_input_tokens": "inputTokens", "actual_output_tokens": "outputTokens",
                "actual_total_tokens": "totalTokens", "actual_cached_input_tokens": "cachedReadTokens",
                "actual_cache_write_input_tokens": "cachedWriteTokens",
                "actual_reasoning_output_tokens": "thoughtTokens",
            }
            usage = {key: totals[field] for field, key in mapping.items() if field in totals}
            if any(type(value) is not int or value < 0 for value in usage.values()):
                raise ValueError("Invalid native Agent token count.")
            # ACP requires all three counts together. A provider can report
            # partial usage, which is retained in the native metadata sidecar.
            if {"inputTokens", "outputTokens", "totalTokens"} <= usage.keys():
                return usage
    return {}
