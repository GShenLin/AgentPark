"""ACP v1 event projection: streaming text, multimodal blocks, tools, plans, usage, and session state."""
from __future__ import annotations

from collections.abc import Callable
import logging
from pathlib import Path

from src.harness.contracts import HarnessResult
from src.harness.events import HarnessEvents
from .acp_content import acp_content_to_output, normalize_acp_plan, normalize_acp_usage
from .acp_tool_state import (
    TERMINAL_TOOL_STATUSES, extract_tool_output, is_background_tool, merge_tool_update, pending_tool,
    tool_awaits_user_reply, tool_can_suspend,
)
from .adapters.cli_session import string_field


logger = logging.getLogger(__name__)


class AcpEvents:
    PENDING_USER_REPLY_MESSAGE = "Waiting for user reply in the next turn."
    BACKGROUND_RUNNING_MESSAGE = "Running in background."
    STATE_UPDATES = {
        "available_commands_update",
        "config_option_update",
        "current_mode_update",
        "session_info_update",
    }
    IGNORED_UPDATES = {
        "user_message_chunk",
        "terminal_update",
        "terminal_output_chunk",
        "notice",
        "compaction_update",
        "compaction_summary_chunk",
        "replay_complete",
        "subagent_update",
        "session_message",
        "session_message_chunk",
    }

    def __init__(
        self,
        events: HarnessEvents,
        *,
        artifacts_dir: Path | None = None,
        on_state_update: Callable[[str, dict], None] | None = None,
        on_turn_state_update: Callable[[dict], None] | None = None,
        pending_tools: dict[str, dict] | None = None,
        tool_calls: dict[str, dict] | None = None,
        resumed_tools: dict[str, dict] | None = None,
        protocol_version: int = 1,
    ):
        self.events = events
        self.artifacts_dir = artifacts_dir
        self.on_state_update = on_state_update
        self.on_turn_state_update = on_turn_state_update
        self.protocol_version = int(protocol_version or 1)
        self.session_id = ""
        self.pending: list[dict] = []
        self.tools = tool_calls if tool_calls is not None else {}
        self.cancellable_tool_calls: set[str] = set()
        self.resumable_tools: dict[str, dict] = {
            call_id: dict(info)
            for call_id, info in (pending_tools or {}).items()
            if isinstance(call_id, str) and call_id and isinstance(info, dict)
        }
        self.resumed_tools: dict[str, dict] = resumed_tools if resumed_tools is not None else {}
        self.resumed_active: set[str] = set()
        self.suspended_tools: dict[str, dict] = {}
        self.message_id: str | None = None
        self.thought_text = ""
        self.reply_text = ""
        self.reply_parts: list[dict] = []
        self.all_parts: list[dict] = []
        self.usage_info: dict = {}
        self.plan_entries: list[dict] = []
        self.completed_tool_in_prompt = False
        self.seen_user_message_ids: set[str] = set()
        self.last_state_update: dict | None = None
        self._streamed_message_ids: set[str] = set()
        self._streamed_thought_ids: set[str] = set()
        self._message_dirty = False
        self._settled = False
        self._usage_recorded = False

    def bind(self, session_id: str) -> None:
        if not session_id:
            raise ValueError("ACP returned an empty session id.")
        self.session_id = session_id
        for params in self.pending:
            self.handle(params)
        self.pending.clear()

    def handle(self, params: dict) -> None:
        if not self.session_id:
            if len(self.pending) >= 100:
                raise ValueError("Too many ACP updates before session creation.")
            self.pending.append(params)
            return
        if params.get("sessionId") != self.session_id:
            raise ValueError("ACP ACP update belongs to a different session.")
        update = params.get("update")
        if not isinstance(update, dict):
            raise ValueError("ACP ACP update must be an object.")
        kind = string_field(update, "sessionUpdate")
        if kind in {"agent_message_chunk", "agent_thought_chunk"}:
            content = update.get("content")
            if not isinstance(content, dict):
                raise ValueError("ACP chunk content must be an object.")
            if kind == "agent_thought_chunk":
                if content.get("type") != "text":
                    raise ValueError("ACP currently supports text thought blocks only.")
                thought_mid = update.get("messageId")
                if isinstance(thought_mid, str) and thought_mid:
                    self._streamed_thought_ids.add(thought_mid)
                text = string_field(content, "text")
                if text:
                    self.thought_text += text
                    self.events.thinking_delta(text)
                return
            message_id = update.get("messageId")
            if message_id is not None and (not isinstance(message_id, str) or not message_id):
                raise ValueError("ACP messageId must be a nonempty string.")
            if message_id:
                self._streamed_message_ids.add(message_id)
            self._append_agent_content_block(content, message_id=message_id)
        elif kind == "agent_message":
            message_id = update.get("messageId")
            if message_id is not None and (not isinstance(message_id, str) or not message_id):
                raise ValueError("ACP messageId must be a nonempty string.")
            blocks = update.get("content")
            if isinstance(blocks, list) and (not message_id or message_id not in self._streamed_message_ids):
                for block in blocks:
                    if isinstance(block, dict):
                        self._append_agent_content_block(block, message_id=message_id)
        elif kind == "agent_thought":
            thought_mid = update.get("messageId")
            blocks = update.get("content")
            if isinstance(blocks, list) and (not isinstance(thought_mid, str) or thought_mid not in self._streamed_thought_ids):
                for block in blocks:
                    if isinstance(block, dict) and block.get("type") == "text":
                        text = block.get("text")
                        if isinstance(text, str) and text:
                            self.thought_text += text
                            self.events.thinking_delta(text)
        elif kind == "user_message":
            user_mid = update.get("messageId")
            if isinstance(user_mid, str) and user_mid:
                self.seen_user_message_ids.add(user_mid)
        elif kind == "state_update":
            self.last_state_update = dict(update)
            if self.on_turn_state_update is not None:
                self.on_turn_state_update(update)
        elif kind in {"tool_call", "tool_call_update"}:
            self._tool(update, initial=kind == "tool_call")
        elif kind == "tool_call_content_chunk":
            self._tool_content_chunk(update)
        elif kind == "usage_update":
            normalized = normalize_acp_usage(update)
            if normalized:
                self.usage_info.update(normalized)
        elif kind in {"plan", "plan_update"}:
            self.plan_entries = normalize_acp_plan(update)
            self.events.plan_update(self.plan_entries)
        elif kind == "plan_removed":
            self.plan_entries = []
            self.events.plan_update([])
        elif kind in self.STATE_UPDATES:
            if self.on_state_update is not None:
                self.on_state_update(kind, update)
        elif kind in self.IGNORED_UPDATES or self.protocol_version >= 2:
            logger.debug("Ignoring ACP v%s session update kind=%s", self.protocol_version, kind)
        else:
            raise ValueError(f"Unsupported ACP ACP update: {kind}")

    def _append_agent_content_block(self, content: dict, *, message_id: str | None) -> None:
        delta_text, resource_part = acp_content_to_output(content, artifacts_dir=self.artifacts_dir)
        if message_id != self.message_id:
            self.commit_message()
            self.reply_text = ""
            self.reply_parts = []
            self._message_dirty = False
            self.message_id = message_id
        if delta_text:
            self.reply_text += delta_text
            self._message_dirty = True
            self.events.text_delta(delta_text)
        if resource_part is not None:
            self.reply_parts.append(resource_part)
            self.all_parts.append(resource_part)
            self._message_dirty = True

    def commit_message(self) -> None:
        if self._message_dirty and (self.reply_text.strip() or self.reply_parts):
            self.events.commit_message(self.reply_text, parts=self.reply_parts or None)
            self._message_dirty = False
            self.thought_text = ""

    def commit_progress(self) -> None:
        if self._message_dirty and (self.reply_text.strip() or self.reply_parts):
            self.events.commit_message(
                self.reply_text,
                parts=self.reply_parts or None,
                role="assistant_progress",
            )
            self.reply_text = ""
            self.reply_parts = []
            self._message_dirty = False
            self.message_id = None
            self.thought_text = ""
            return
        if self.thought_text.strip():
            self.events.commit_message(self.thought_text, role="assistant_progress")
        if self._message_dirty and not self.reply_text.strip() and not self.reply_parts:
            self.reply_text = ""
            self._message_dirty = False
            self.message_id = None
        self.thought_text = ""

    def _update_resumed_tool(self, call_id: str, update: dict) -> None:
        tool = self.resumed_tools[call_id]
        merge_tool_update(tool, update)
        if update.get("rawInput") is not None:
            tool["arguments"] = update["rawInput"]
        status = tool.get("status")
        if status in TERMINAL_TOOL_STATUSES:
            self.resumed_active.discard(call_id)
            if status in {"failed", "cancelled"} or is_background_tool(tool, tool.get("arguments")):
                resumed_id = f"{call_id}:resumed"
                output = extract_tool_output(tool)
                if status == "cancelled" and not output:
                    output = "Cancelled."
                self.events.tool(
                    call_id=resumed_id,
                    name=tool["name"],
                    phase="running",
                    value=tool.get("arguments"),
                )
                self.events.tool(
                    call_id=resumed_id,
                    name=tool["name"],
                    phase="completed",
                    value=output,
                    error=status in {"failed", "cancelled"},
                    status="cancelled" if status == "cancelled" else None,
                )

    def _amend_terminal_tool(self, call_id: str, tool: dict, update: dict, *, projection_id: str) -> None:
        status = tool.get("status")
        if update.get("status") not in (None, status):
            raise ValueError(f"ACP tool {call_id!r} changed terminal status {status!r} to {update['status']!r}.")
        merge_tool_update(tool, update)
        if projection_id in self.events.tools:
            self.events.amend_tool_result(
                projection_id, name=tool["name"], arguments=tool.get("rawInput", tool.get("arguments")),
                value=extract_tool_output(tool),
            )

    def _update_tool_capabilities(self, call_id: str, update: dict) -> None:
        if "capabilities" not in update:
            return
        caps = update.get("capabilities")
        if isinstance(caps, dict) and caps.get("cancel") is not None:
            self.cancellable_tool_calls.add(call_id)
        else:
            self.cancellable_tool_calls.discard(call_id)

    def _tool_content_chunk(self, update: dict) -> None:
        call_id = update.get("toolCallId")
        if not isinstance(call_id, str) or not call_id:
            return
        chunk = update.get("content")
        if chunk is None:
            return
        tool = self.tools.get(call_id) or self.resumed_tools.get(call_id)
        if tool is None:
            return
        existing = tool.get("content")
        if not isinstance(existing, list):
            existing = []
            tool["content"] = existing
        existing.append(chunk)

    def is_tool_active(self, call_id: str) -> bool:
        return call_id in self.events.started or call_id in self.resumed_active

    def is_tool_cancellable(self, call_id: str) -> bool:
        return call_id in self.cancellable_tool_calls and self.is_tool_active(call_id)

    def tool_name(self, call_id: str) -> str:
        tool = self.tools.get(call_id) or self.resumed_tools.get(call_id) or {}
        name = tool.get("name")
        return name.strip() if isinstance(name, str) and name.strip() else ""

    def _tool(self, update: dict, *, initial: bool) -> None:
        self._settled = False
        call_id = string_field(update, "toolCallId")
        if not call_id:
            raise ValueError("ACP tool requires a nonempty id.")
        status = update.get("status")
        valid_statuses = (
            (None, "pending", "in_progress", "paused", "completed", "failed", "cancelled")
            if self.protocol_version >= 2
            else (None, "pending", "in_progress", "completed", "failed")
        )
        if status not in valid_statuses and not (self.protocol_version >= 2 and isinstance(status, str)):
            raise ValueError(f"Unsupported ACP tool status: {status}")
        name = string_field(update, "name") if update.get("name") is not None else None
        # In ACP v2 `tool_call_update` is an upsert: the first event for a toolCallId creates it.
        upsert_start = (
            not initial
            and self.protocol_version >= 2
            and call_id not in self.tools
            and call_id not in self.resumed_tools
            and call_id not in self.resumed_active
            and call_id not in self.resumable_tools
        )
        if initial or upsert_start:
            if (call_id in self.tools or call_id in self.resumed_tools) and call_id not in self.resumable_tools:
                raise ValueError("Duplicate ACP tool call.")
            if initial:
                title = string_field(update, "title")
                name = title if name is None else name
            else:
                raw_title = update.get("title")
                raw_kind = update.get("kind")
                title = raw_title.strip() if isinstance(raw_title, str) and raw_title.strip() else ""
                kind_label = raw_kind.strip() if isinstance(raw_kind, str) and raw_kind.strip() else ""
                name = name or title or kind_label or "tool"
            self.resumable_tools.pop(call_id, None)
            self.commit_progress()
            self.tools[call_id] = {"name": name}
            self.events.tool(call_id=call_id, name=name, phase="running", value=update.get("rawInput"))
        elif call_id in self.tools and call_id in self.events.started:
            pass
        elif call_id in self.resumed_active:
            self._update_tool_capabilities(call_id, update)
            self._update_resumed_tool(call_id, update)
            if self.resumed_tools[call_id].get("status") in TERMINAL_TOOL_STATUSES:
                self.cancellable_tool_calls.discard(call_id)
            return
        elif call_id in self.resumable_tools:
            prior = self.resumable_tools.pop(call_id)
            prior_name = str(prior.get("name") or "").strip()
            if name is None:
                if prior_name:
                    name = prior_name
                elif self.protocol_version < 2:
                    name = string_field(update, "title")
                else:
                    raw_title = update.get("title")
                    name = raw_title.strip() if isinstance(raw_title, str) and raw_title.strip() else "tool"
            arguments = update["rawInput"] if update.get("rawInput") is not None else prior.get("arguments")
            self.resumed_tools[call_id] = {**prior, "name": name, "arguments": arguments}
            self.resumed_active.add(call_id)
            self._update_tool_capabilities(call_id, update)
            self._update_resumed_tool(call_id, update)
            if self.resumed_tools[call_id].get("status") in TERMINAL_TOOL_STATUSES:
                self.cancellable_tool_calls.discard(call_id)
            return
        elif call_id in self.resumed_tools:
            tool = self.resumed_tools[call_id]
            if tool.get("status") in TERMINAL_TOOL_STATUSES:
                projection_id = f"{call_id}:resumed"
                self._amend_terminal_tool(call_id, tool, update, projection_id=projection_id)
            else:
                logger.debug("Received a late ACP update for locally cancelled resumed tool %s", call_id)
            return
        elif call_id in self.tools:
            tool = self.tools[call_id]
            if tool.get("status") in TERMINAL_TOOL_STATUSES:
                self._amend_terminal_tool(call_id, tool, update, projection_id=call_id)
            else:
                # A cancel-and-reprompt can retire a call before the agent sends its final update.
                logger.debug("Received a late ACP update for locally cancelled tool %s", call_id)
            return
        else:
            raise ValueError(f"ACP tool update has no active call: {call_id!r}.")
        tool = self.tools[call_id]
        self._update_tool_capabilities(call_id, update)
        merge_tool_update(tool, update)
        if update.get("rawInput") is not None:
            self.events.tools[call_id]["arguments"] = update["rawInput"]
        status = tool.get("status")
        if status in TERMINAL_TOOL_STATUSES:
            self.cancellable_tool_calls.discard(call_id)
            if status == "completed":
                self.completed_tool_in_prompt = True
            output = extract_tool_output(tool)
            if status == "cancelled" and not output:
                output = "Cancelled."
            self.events.tool(
                call_id=call_id,
                name=tool["name"],
                phase="completed",
                value=output,
                error=status in {"failed", "cancelled"},
                status="cancelled" if status == "cancelled" else None,
            )

    def _active_tool_pairs(self) -> list[tuple[dict, object]]:
        return [
            *((self.tools.get(cid, {}), self.events.tools.get(cid, {}).get("arguments")) for cid in self.events.started),
            *((self.resumed_tools.get(cid, {}), self.resumed_tools.get(cid, {}).get("arguments")) for cid in self.resumed_active),
        ]

    def has_unfinished_tools(self) -> bool:
        pairs = [*self._active_tool_pairs(), *((info, info.get("arguments")) for info in self.resumable_tools.values())]
        return any(not is_background_tool(tool, args) for tool, args in pairs)

    def has_suspendable_pending_tools(self) -> bool:
        pairs = self._active_tool_pairs()
        return bool(pairs) and bool(self.reply_text.strip() or self.all_parts) and all(
            tool_can_suspend(tool, args) for tool, args in pairs
        )

    def has_pending_question_tools(self) -> bool:
        return self.has_suspendable_pending_tools() and any(
            tool_awaits_user_reply(tool, args) for tool, args in self._active_tool_pairs()
        )

    def _resumable_entries(self) -> dict[str, dict]:
        return {
            **self.resumable_tools,
            **{cid: self.resumed_tools[cid] for cid in self.resumed_active},
        }

    def preserved_background_tools(self) -> dict[str, dict]:
        return {
            cid: pending_tool(info, info.get("arguments"))
            for cid, info in self._resumable_entries().items()
            if info.get("name") and is_background_tool(info, info.get("arguments"))
        }

    def all_active_tools(self) -> dict[str, dict]:
        """Checkpoint in-flight calls, including terminal bindings, for broker reattach."""
        active = {
            cid: pending_tool(info, info.get("arguments"))
            for cid, info in self._resumable_entries().items() if info.get("name")
        }
        for cid in self.events.started:
            active[cid] = pending_tool(self.tools[cid], self.events.tools[cid].get("arguments"))
        return active

    def _settle_started(self, suspended: dict[str, dict], *, background_only: bool) -> None:
        for cid in list(self.events.started):
            entry = pending_tool(self.tools[cid], self.events.tools[cid].get("arguments"))
            background = entry.get("background") is True
            if background_only and not background:
                continue
            suspended[cid] = entry
            self.events.tool(
                call_id=cid,
                name=entry["name"],
                phase="completed",
                value=self.BACKGROUND_RUNNING_MESSAGE if background else self.PENDING_USER_REPLY_MESSAGE,
                status="running" if background else "pending",
            )

    def settle_background_tools(self) -> dict[str, dict]:
        """Settle and return daemon/background tools so preserved turns carry them across replies."""
        suspended = self.preserved_background_tools()
        self._settle_started(suspended, background_only=True)
        return suspended

    def settle_suspended_tools(self) -> dict[str, dict]:
        if self._settled:
            return dict(self.suspended_tools)
        if (self.events.started or self.resumed_active) and not self.has_suspendable_pending_tools():
            raise ValueError("ACP returned with unfinished tool calls.")
        suspended = self.preserved_background_tools()
        self._settle_started(suspended, background_only=False)
        for cid in self.resumed_active:
            tool = self.resumed_tools[cid]
            suspended[cid] = pending_tool(tool, tool.get("arguments"))
        self.resumed_active.clear()
        self.suspended_tools = suspended
        self._settled = True
        return dict(suspended)

    def record_usage(self, result: dict) -> None:
        if self._usage_recorded:
            return
        result_usage = normalize_acp_usage(result)
        if result_usage:
            self.usage_info.update(result_usage)
        if self.usage_info:
            self.events.record_usage(self.usage_info)
        self._usage_recorded = True

    def finish(self, result: dict) -> HarnessResult:
        if result.get("stopReason") != "end_turn":
            err = result.get("error")
            if isinstance(err, dict) and err.get("message"):
                raise RuntimeError(f"ACP turn ended: {result.get('stopReason')} ({err.get('message')})")
            raise RuntimeError(f"ACP turn ended: {result.get('stopReason')}")
        self.settle_suspended_tools()
        self.record_usage(result)
        if not self.reply_text and not self.all_parts:
            raise RuntimeError("ACP ended without assistant text.")
        self.commit_message()
        return self.events.done(self.reply_text, parts=self.reply_parts or None)
