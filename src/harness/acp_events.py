"""ACP v1 event projection: streaming text, multimodal blocks, tools, plans, usage, and session state."""
from __future__ import annotations

from collections.abc import Callable
import logging
from pathlib import Path

from src.harness.contracts import HarnessResult
from src.harness.events import HarnessEvents
from .acp_content import acp_content_to_output, normalize_acp_plan, normalize_acp_usage
from .adapters.cli_session import string_field


logger = logging.getLogger(__name__)
TERMINAL_TOOL_STATUSES = {"completed", "failed"}


class AcpEvents:
    PENDING_USER_REPLY_MESSAGE = "Waiting for user reply in the next turn."
    BACKGROUND_RUNNING_MESSAGE = "Running in background."
    STATE_UPDATES = {
        "available_commands_update",
        "config_option_update",
        "current_mode_update",
        "session_info_update",
    }
    IGNORED_UPDATES = {"user_message_chunk"}

    def __init__(
        self,
        events: HarnessEvents,
        *,
        artifacts_dir: Path | None = None,
        on_state_update: Callable[[str, dict], None] | None = None,
        pending_tools: dict[str, dict] | None = None,
        tool_calls: dict[str, dict] | None = None,
        resumed_tools: dict[str, dict] | None = None,
    ):
        self.events = events
        self.artifacts_dir = artifacts_dir
        self.on_state_update = on_state_update
        self.session_id = ""
        self.pending: list[dict] = []
        self.tools = tool_calls if tool_calls is not None else {}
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
                text = string_field(content, "text")
                if text:
                    self.thought_text += text
                    self.events.thinking_delta(text)
                return
            delta_text, resource_part = acp_content_to_output(content, artifacts_dir=self.artifacts_dir)
            message_id = update.get("messageId")
            if message_id is not None and (not isinstance(message_id, str) or not message_id):
                raise ValueError("ACP messageId must be a nonempty string.")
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
        elif kind in {"tool_call", "tool_call_update"}:
            self._tool(update, initial=kind == "tool_call")
        elif kind == "usage_update":
            normalized = normalize_acp_usage(update)
            if normalized:
                self.usage_info.update(normalized)
        elif kind == "plan":
            self.plan_entries = normalize_acp_plan(update)
            self.events.plan_update(self.plan_entries)
        elif kind in self.STATE_UPDATES:
            if self.on_state_update is not None:
                self.on_state_update(kind, update)
        elif kind not in self.IGNORED_UPDATES:
            raise ValueError(f"Unsupported ACP ACP update: {kind}")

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

    @staticmethod
    def _is_daemon_tool(tool: dict, arguments: object = None) -> bool:
        if tool.get("background") is True:
            return True
        raw_input = tool.get("rawInput") if isinstance(tool.get("rawInput"), dict) else None
        args = raw_input if raw_input is not None else (arguments if isinstance(arguments, dict) else None)
        return isinstance(args, dict) and args.get("IsDaemon") is True

    @classmethod
    def _tool_can_suspend(cls, tool: dict, arguments: object = None) -> bool:
        status = tool.get("status")
        if status == "pending":
            return True
        return status in (None, "in_progress") and cls._is_daemon_tool(tool, arguments)

    @classmethod
    def _tool_awaits_user_reply(cls, tool: dict, arguments: object = None) -> bool:
        return tool.get("status") == "pending" and not cls._is_daemon_tool(tool, arguments)

    @staticmethod
    def _extract_tool_output(tool: dict) -> object:
        output = tool["rawOutput"] if "rawOutput" in tool else tool.get("content", [])
        if "rawOutput" in tool and tool.get("content"):
            output = {"output": tool["rawOutput"], "content": tool["content"]}
        return output

    def _update_resumed_tool(self, call_id: str, update: dict) -> None:
        tool = self.resumed_tools[call_id]
        tool.update({key: value for key, value in update.items() if value is not None})
        if update.get("rawInput") is not None:
            tool["arguments"] = update["rawInput"]
        status = tool.get("status")
        if status in TERMINAL_TOOL_STATUSES:
            self.resumed_active.discard(call_id)
            if status == "failed":
                resumed_id = f"{call_id}:resumed"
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
                    value=self._extract_tool_output(tool),
                    error=True,
                )

    def _amend_terminal_tool(self, call_id: str, tool: dict, update: dict, *, projection_id: str | None) -> None:
        status = tool.get("status")
        if update.get("status") not in (None, status):
            raise ValueError(f"ACP tool {call_id!r} changed terminal status {status!r} to {update['status']!r}.")
        tool.update({key: value for key, value in update.items() if value is not None})
        if projection_id is not None and projection_id in self.events.tools:
            self.events.amend_tool_result(
                projection_id, name=tool["name"], arguments=tool.get("rawInput", tool.get("arguments")),
                value=self._extract_tool_output(tool),
            )

    def _tool(self, update: dict, *, initial: bool) -> None:
        self._settled = False
        call_id = string_field(update, "toolCallId")
        if not call_id:
            raise ValueError("ACP tool requires a nonempty id.")
        status = update.get("status")
        if status not in (None, "pending", "in_progress", "completed", "failed"):
            raise ValueError(f"Unsupported ACP tool status: {status}")
        name = string_field(update, "name") if update.get("name") is not None else None
        if initial:
            if (call_id in self.tools or call_id in self.resumed_tools) and call_id not in self.resumable_tools:
                raise ValueError("Duplicate ACP tool call.")
            title = string_field(update, "title")
            name = title if name is None else name
            self.resumable_tools.pop(call_id, None)
            self.commit_progress()
            self.tools[call_id] = {"name": name}
            self.events.tool(call_id=call_id, name=name, phase="running", value=update.get("rawInput"))
        elif call_id in self.tools and call_id in self.events.started:
            pass
        elif call_id in self.resumed_active:
            self._update_resumed_tool(call_id, update)
            return
        elif call_id in self.resumable_tools:
            prior = self.resumable_tools.pop(call_id)
            name = (
                name if name is not None
                else str(prior.get("name") or "").strip() or string_field(update, "title")
            )
            arguments = update["rawInput"] if update.get("rawInput") is not None else prior.get("arguments")
            resumed_entry: dict = {"name": name, "arguments": arguments}
            if prior.get("background") is True:
                resumed_entry["background"] = True
            self.resumed_tools[call_id] = resumed_entry
            self.resumed_active.add(call_id)
            self._update_resumed_tool(call_id, update)
            return
        elif call_id in self.resumed_tools:
            tool = self.resumed_tools[call_id]
            if tool.get("status") in TERMINAL_TOOL_STATUSES:
                projection_id = f"{call_id}:resumed" if tool.get("status") == "failed" else None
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
        tool.update({key: value for key, value in update.items() if value is not None})
        if update.get("rawInput") is not None:
            self.events.tools[call_id]["arguments"] = update["rawInput"]
        status = tool.get("status")
        if status in TERMINAL_TOOL_STATUSES:
            if status == "completed":
                self.completed_tool_in_prompt = True
            self.events.tool(
                call_id=call_id,
                name=tool["name"],
                phase="completed",
                value=self._extract_tool_output(tool),
                error=status == "failed",
            )

    def _active_tool_pairs(self) -> list[tuple[dict, object]]:
        return [
            *((self.tools.get(cid, {}), self.events.tools.get(cid, {}).get("arguments")) for cid in self.events.started),
            *((self.resumed_tools.get(cid, {}), self.resumed_tools.get(cid, {}).get("arguments")) for cid in self.resumed_active),
        ]

    def has_unfinished_tools(self) -> bool:
        pairs = [*self._active_tool_pairs(), *((info, info.get("arguments")) for info in self.resumable_tools.values())]
        return any(not self._is_daemon_tool(tool, args) for tool, args in pairs)

    def has_suspendable_pending_tools(self) -> bool:
        pairs = self._active_tool_pairs()
        return bool(pairs) and bool(self.reply_text.strip() or self.all_parts) and all(
            self._tool_can_suspend(tool, args) for tool, args in pairs
        )

    def has_pending_question_tools(self) -> bool:
        return self.has_suspendable_pending_tools() and any(
            self._tool_awaits_user_reply(tool, args) for tool, args in self._active_tool_pairs()
        )

    def preserved_background_tools(self) -> dict[str, dict]:
        sources = [
            *self.resumable_tools.items(),
            *((cid, self.resumed_tools.get(cid, {})) for cid in self.resumed_active),
        ]
        return {
            cid: {"name": info["name"], "arguments": info.get("arguments"), "background": True}
            for cid, info in sources
            if info.get("name") and self._is_daemon_tool(info, info.get("arguments"))
        }

    def all_active_tools(self) -> dict[str, dict]:
        """Snapshot all active/resumable tools so detach/reattach never drops in-flight tool state."""
        active: dict[str, dict] = {}
        for cid, info in self.resumable_tools.items():
            if info.get("name"):
                entry: dict = {"name": info["name"], "arguments": info.get("arguments")}
                if info.get("background") is True or self._is_daemon_tool(info, info.get("arguments")):
                    entry["background"] = True
                active[cid] = entry
        for cid in self.resumed_active:
            info = self.resumed_tools.get(cid, {})
            if info.get("name"):
                entry = {"name": info["name"], "arguments": info.get("arguments")}
                if info.get("background") is True or self._is_daemon_tool(info, info.get("arguments")):
                    entry["background"] = True
                active[cid] = entry
        for cid in self.events.started:
            tool = self.tools.get(cid, {})
            name = tool.get("name")
            if name:
                arguments = self.events.tools.get(cid, {}).get("arguments")
                entry = {"name": name, "arguments": arguments}
                if self._is_daemon_tool(tool, arguments):
                    entry["background"] = True
                active[cid] = entry
        return active

    def settle_background_tools(self) -> dict[str, dict]:
        """Settle and return daemon/background tools so preserved turns carry them across replies."""
        suspended = self.preserved_background_tools()
        for call_id in list(self.events.started):
            tool = self.tools.get(call_id, {})
            name = tool.get("name")
            arguments = self.events.tools.get(call_id, {}).get("arguments")
            if not name or not self._is_daemon_tool(tool, arguments):
                continue
            suspended[call_id] = {"name": name, "arguments": arguments, "background": True}
            self.events.tool(
                call_id=call_id,
                name=name,
                phase="completed",
                value=self.BACKGROUND_RUNNING_MESSAGE,
                status="running",
            )
        return suspended

    def settle_suspended_tools(self) -> dict[str, dict]:
        if not self.events.started and not self.resumed_active:
            if not self._settled:
                self.suspended_tools = self.preserved_background_tools()
                self._settled = True
            return dict(self.suspended_tools)
        if not self.has_suspendable_pending_tools():
            raise ValueError("ACP returned with unfinished tool calls.")
        suspended = self.preserved_background_tools()
        for call_id in list(self.events.started):
            tool = self.tools[call_id]
            name = tool["name"]
            arguments = self.events.tools[call_id].get("arguments")
            is_daemon = self._is_daemon_tool(tool, arguments)
            entry: dict = {"name": name, "arguments": arguments}
            if is_daemon:
                entry["background"] = True
            suspended[call_id] = entry
            self.events.tool(
                call_id=call_id,
                name=name,
                phase="completed",
                value=self.BACKGROUND_RUNNING_MESSAGE if is_daemon else self.PENDING_USER_REPLY_MESSAGE,
                status="running" if is_daemon else "pending",
            )
        for call_id in list(self.resumed_active):
            tool = self.resumed_tools[call_id]
            arguments = tool.get("arguments")
            is_daemon = self._is_daemon_tool(tool, arguments)
            entry = {"name": tool["name"], "arguments": arguments}
            if is_daemon:
                entry["background"] = True
            suspended[call_id] = entry
            self.resumed_active.discard(call_id)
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
            raise RuntimeError(f"ACP turn ended: {result.get('stopReason')}")
        self.settle_suspended_tools()
        self.record_usage(result)
        if not self.reply_text and not self.all_parts:
            raise RuntimeError("ACP ended without assistant text.")
        self.commit_message()
        return self.events.done(self.reply_text, parts=self.reply_parts or None)
