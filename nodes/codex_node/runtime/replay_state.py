"""Unfinished-item replay hydration and MCP tool progress coalescing."""
from __future__ import annotations

from typing import Any

REPLAY_OUTPUT_TRUNCATION_CHARS = 20_000


class ReplayAndProgressState:
    """Tracks resume-replayed item prefixes, terminal item seals, and MCP progress coalescing."""

    def __init__(self) -> None:
        self.replayed_truncated_calls: set[str] = set()
        self.completed_item_ids: set[str] = set()
        self.active_message_id: str = ""
        self._last_emitted_progress: dict[str, str] = {}
        self._pending_progress: dict[str, dict[str, Any]] = {}

    def is_completed(self, item_id: str) -> bool:
        return bool(item_id) and item_id in self.completed_item_ids

    def mark_completed(self, item_id: str) -> None:
        if item_id:
            self.completed_item_ids.add(item_id)
            self.clear_mcp_progress(item_id)

    def hydrate_agent_message_start(self, item_id: str, text: str, current_text: str) -> tuple[str | None, bool]:
        """Compute delta for an unfinished `agentMessage` `item/started`.

        Returns (delta, reset_needed). Never re-hydrates an already-completed item.
        """
        if item_id and item_id in self.completed_item_ids:
            return None, False
        reset = bool(item_id and self.active_message_id and item_id != self.active_message_id)
        if item_id:
            self.active_message_id = item_id
        replayed = str(text or "")
        if not replayed:
            return None, reset
        effective_current = "" if reset else current_text
        if not effective_current:
            return replayed, reset
        if effective_current == replayed or effective_current.startswith(replayed):
            return None, False
        if replayed.startswith(effective_current):
            return replayed[len(effective_current) :], False
        return None, False

    def hydrate_command_output_start(
        self,
        call_id: str,
        aggregated_output: str,
        existing_output: str,
    ) -> tuple[str, bool]:
        """Merge replayed command output without letting a 20k tail clobber full local history."""
        replayed = str(aggregated_output or "")
        if not replayed:
            return existing_output, call_id in self.replayed_truncated_calls
        truncated = len(replayed) >= REPLAY_OUTPUT_TRUNCATION_CHARS
        if truncated:
            self.replayed_truncated_calls.add(call_id)
        if not existing_output:
            return replayed, truncated
        if existing_output.endswith(replayed):
            return existing_output, call_id in self.replayed_truncated_calls
        if replayed.startswith(existing_output):
            return replayed, truncated
        # Check suffix/prefix overlap BEFORE assuming truncated tail adds nothing.
        max_overlap = min(len(existing_output), len(replayed))
        for k in range(max_overlap, 0, -1):
            if existing_output.endswith(replayed[:k]):
                return existing_output + replayed[k:], call_id in self.replayed_truncated_calls
        if len(existing_output) > len(replayed) and truncated:
            return existing_output, True
        return existing_output, call_id in self.replayed_truncated_calls

    def record_mcp_progress(self, params: dict[str, Any], *, coalesce: bool = False) -> dict[str, Any] | None:
        """Process upstream `item/mcpToolCall/progress` (`threadId`, `turnId`, `itemId`, `message`)."""
        call_id = str(params.get("itemId") or "").strip()
        if not call_id or call_id in self.completed_item_ids:
            return None
        message = str(params.get("message") or "").strip()
        if not message:
            return None
        if self._last_emitted_progress.get(call_id) == message and call_id not in self._pending_progress:
            return None
        payload = {
            "call_id": call_id,
            "message": message,
        }
        thread_id = str(params.get("threadId") or "").strip()
        turn_id = str(params.get("turnId") or "").strip()
        if thread_id:
            payload["thread_id"] = thread_id
        if turn_id:
            payload["turn_id"] = turn_id
        if coalesce:
            self._pending_progress[call_id] = payload
            return None
        self._pending_progress.pop(call_id, None)
        self._last_emitted_progress[call_id] = message
        return payload

    def flush_mcp_progress(self) -> list[dict[str, Any]]:
        """Flush latest coalesced progress per active call_id for slow consumers."""
        flushed: list[dict[str, Any]] = []
        for call_id, payload in list(self._pending_progress.items()):
            del self._pending_progress[call_id]
            if call_id in self.completed_item_ids:
                continue
            if self._last_emitted_progress.get(call_id) == payload["message"]:
                continue
            self._last_emitted_progress[call_id] = payload["message"]
            flushed.append(payload)
        return flushed

    def clear_mcp_progress(self, call_id: str) -> None:
        self._last_emitted_progress.pop(call_id, None)
        self._pending_progress.pop(call_id, None)


def normalize_provider_usage(raw: Any) -> dict[str, int]:
    if not isinstance(raw, dict):
        return {}
    fields = {
        "input_tokens": ("inputTokens", "input_tokens"),
        "output_tokens": ("outputTokens", "output_tokens"),
        "total_tokens": ("totalTokens", "total_tokens"),
        "cached_input_tokens": ("cachedInputTokens", "cached_input_tokens"),
        "cache_write_input_tokens": ("cacheWriteInputTokens", "cache_write_input_tokens"),
        "reasoning_output_tokens": ("reasoningOutputTokens", "reasoning_output_tokens"),
    }
    usage: dict[str, int] = {}
    for normalized_name, source_names in fields.items():
        for source_name in source_names:
            value = raw.get(source_name)
            if isinstance(value, bool) or value is None:
                continue
            try:
                usage[normalized_name] = max(0, int(value))
            except (TypeError, ValueError):
                continue
            break
    return usage


__all__ = ["REPLAY_OUTPUT_TRUNCATION_CHARS", "ReplayAndProgressState", "normalize_provider_usage"]
