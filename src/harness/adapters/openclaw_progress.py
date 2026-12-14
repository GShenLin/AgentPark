"""OpenClaw public Gateway agent events projected into node progress."""
from __future__ import annotations

import json
from src.harness.events import HarnessEvents
from .cli_session import string_field


class OpenClawProgress:
    def __init__(self, events: HarnessEvents):
        self.events = events
        self.sequences: dict[str, int] = {}
        self.assistant_text: dict[str, str] = {}

    def handle(self, event: dict) -> None:
        if not isinstance(event, dict) or not isinstance(event.get("data"), dict):
            raise ValueError("OpenClaw event requires an object payload.")
        run_id = string_field(event, "runId")
        sequence = event.get("seq")
        if not run_id or type(sequence) is not int or sequence <= self.sequences.get(run_id, 0):
            raise ValueError("OpenClaw progress events must be ordered per run.")
        self.sequences[run_id] = sequence
        stream, data = string_field(event, "stream"), event["data"]
        if stream == "item" and data.get("kind") == "preamble":
            text = string_field(data, "progressText")
            self.events.text_snapshot(text)
            if data.get("phase") == "end":
                self.events.commit_message(text)
            return
        if stream in {"usage", "item", "command_output"}:
            # Gateway also publishes transcript/usage projections; text and tool
            # streams below already carry their user-visible contents.
            return
        if stream == "assistant":
            delta = string_field(data, "delta")
            if data.get("replace") is True:
                self.assistant_text[run_id] = string_field(data, "text")
                self.events.text_snapshot(self.assistant_text[run_id])
            else:
                self.assistant_text[run_id] = self.assistant_text.get(run_id, "") + delta
                self.events.text_delta(delta)
        elif stream == "thinking":
            self.events.thinking_delta(string_field(data, "delta"))
        elif stream == "tool":
            self.tool(run_id, data)
        elif stream in {"lifecycle", "compaction", "approval", "error"}:
            if stream == "lifecycle" and data.get("phase") == "end":
                self.events.commit_message(self.assistant_text.pop(run_id, ""))
            self.notice(stream, data)
        else:
            raise ValueError(f"Unsupported OpenClaw progress stream: {stream}")

    def tool(self, run_id: str, data: dict) -> None:
        native_id = string_field(data, "toolCallId")
        if not native_id:
            raise ValueError("OpenClaw tool requires a nonempty toolCallId.")
        call_id = run_id + ":" + native_id
        name, phase = string_field(data, "name"), string_field(data, "phase")
        if phase == "input_delta":
            # Native file-edit counters arrive while arguments are generated,
            # before tool execution starts. They do not create a running tool.
            diff = data.get("diff")
            if not isinstance(diff, dict) or any(
                    type(diff.get(key)) is not int or diff[key] < 0 for key in ("added", "removed")):
                raise ValueError("OpenClaw input_delta requires nonnegative integer diff counters.")
            self.notice("tool_input", data, call_id=call_id)
        elif phase == "review":
            review = data.get("review")
            if not isinstance(review, dict) or not string_field(review, "id"):
                raise ValueError("OpenClaw tool review requires a review id.")
            if string_field(review, "status") not in {"in_progress", "approved", "denied", "aborted"}:
                raise ValueError("Unsupported OpenClaw tool review status.")
            self.notice("tool_review", data, call_id=call_id)
        elif phase == "start":
            if call_id in self.events.started:
                raise ValueError("Duplicate OpenClaw tool start.")
            self.events.tool(call_id=call_id, name=name, phase="running", value=data["args"])
        elif phase == "result":
            if type(data.get("isError")) is not bool:
                raise ValueError("OpenClaw tool result requires isError.")
            self.events.tool(call_id=call_id, name=name, phase="completed",
                             value=data.get("result"), error=data["isError"])
        elif phase == "update":
            if call_id not in self.events.started:
                raise ValueError("OpenClaw tool update has no matching start.")
            self.notice("tool_update", data, call_id=call_id)
        else:
            raise ValueError(f"Unsupported OpenClaw tool phase: {phase}")

    def notice(self, stage: str, data: dict, *, call_id: str = "") -> None:
        labels = {"lifecycle": "OpenClaw run",
                  "compaction": "Context compaction", "approval": "Approval",
                  "error": "OpenClaw error", "tool_update": "Tool progress",
                  "tool_input": "Preparing tool arguments", "tool_review": "Tool review"}
        name = labels[stage]
        if isinstance(data.get("phase"), str):
            name += ": " + data["phase"]
        if stage == "tool_update":
            name = string_field(data, "name") + ": running"
        elif stage == "tool_input":
            diff = data["diff"]
            name = f"{data['name']}: preparing (+{diff['added']} / -{diff['removed']} lines)"
        elif stage == "tool_review":
            name = f"{data['name']}: review {data['review']['status']}"
        self.events.emit({"type": "runtime_notice", "provider": "openclaw", "source": "openclaw",
                          "name": name, "stage": "openclaw_" + stage,
                          **({"call_id": call_id} if call_id else {}),
                          "message": json.dumps(data, ensure_ascii=False)})

    def finish(self) -> None:
        if self.events.started:
            raise RuntimeError("OpenClaw exited with unfinished tool calls.")
