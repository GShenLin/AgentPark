from __future__ import annotations

import threading
import time
from collections.abc import Callable
from src.node_stream_protocol import NODE_RESPONSE_STARTED
from .node_live_responses import (
    merge_activity, project_response_text, commit_assistant_message,
    start_response, update_completed_activity,
)
from .node_live_payload import MAX_LIVE_ACTIVITY_BLOCKS, MAX_LIVE_MEDIA_CHUNKS, compact_live_event


class NodeLiveOutputStore:
    def __init__(self, on_change: Callable[[str, str, dict], None] | None = None) -> None:
        self._lock = threading.Lock()
        self._condition = threading.Condition(self._lock)
        self._items: dict[tuple[str, str], dict] = {}
        self._versions: dict[tuple[str, str], int] = {}
        self._on_change = on_change

    @staticmethod
    def _key(graph_id: str, node_id: str) -> tuple[str, str]:
        return (str(graph_id or "default").strip() or "default", str(node_id or "").strip())

    def update(
        self,
        graph_id: str,
        node_id: str,
        text: str,
        *,
        trace_id: str = "",
        delta: str = "",
    ) -> None:
        key = self._key(graph_id, node_id)
        if not key[1]:
            return
        now = time.time()
        with self._condition:
            version = int(self._versions.get(key) or 0) + 1
            self._versions[key] = version
            current = self._items.get(key) if isinstance(self._items.get(key), dict) else {}
            previous = str((current or {}).get("text") or "")
            next_text, source_state = project_response_text(current, "text", str(text or ""))
            next_delta = str(delta or "")
            snapshot_required = not (
                len(next_text) == len(previous) + len(next_delta)
                and next_text.startswith(previous)
                and next_text.endswith(next_delta)
            )
            self._items[key] = {
                **current, **source_state,
                "text": next_text,
                "thinking_text": str((current or {}).get("thinking_text") or ""),
                "live_delta": "" if snapshot_required else next_delta,
                "thinking_delta": "",
                "snapshot_required": snapshot_required,
                "event_type": "", "event": None,
                "activity_blocks": self._copy_activity_blocks(current),
                "activity_blocks_changed": False,
                "media_chunks": self._copy_media_chunks(current),
                "trace_id": str(trace_id or ""),
                "updated_at": now,
                "is_streaming": True,
                "version": version,
                # Persist interactive_session_id across text updates so it is
                # not erased before the SSE client can observe stdin_ready.
                "interactive_session_id": str((current or {}).get("interactive_session_id") or ""),
            }
            self._condition.notify_all()
        self._notify_change(key)

    def update_thinking(
        self,
        graph_id: str,
        node_id: str,
        text: str,
        *,
        trace_id: str = "",
        event: dict | None = None,
        delta: str = "",
    ) -> None:
        key = self._key(graph_id, node_id)
        if not key[1]:
            return
        now = time.time()
        with self._condition:
            version = int(self._versions.get(key) or 0) + 1
            self._versions[key] = version
            current = self._items.get(key) if isinstance(self._items.get(key), dict) else {}
            previous = str((current or {}).get("thinking_text") or "")
            next_text, source_state = project_response_text(current, "thinking_text", str(text or ""))
            next_delta = str(delta or "")
            snapshot_required = not (
                len(next_text) == len(previous) + len(next_delta)
                and next_text.startswith(previous)
                and next_text.endswith(next_delta)
            )
            self._items[key] = {
                **current, **source_state,
                "text": str((current or {}).get("text") or ""),
                "thinking_text": next_text,
                "live_delta": "",
                "thinking_delta": "" if snapshot_required else next_delta,
                "snapshot_required": snapshot_required,
                "activity_blocks": self._copy_activity_blocks(current),
                "activity_blocks_changed": False,
                "media_chunks": self._copy_media_chunks(current),
                "trace_id": str(trace_id or (current or {}).get("trace_id") or ""),
                "updated_at": now,
                "is_streaming": True,
                "version": version,
                "event_type": "node_thinking_delta",
                "event": compact_live_event(
                    {
                        "type": str((event or {}).get("type") or "node_thinking_delta"),
                        "delta": next_delta,
                    }
                ),
                "interactive_session_id": str((current or {}).get("interactive_session_id") or ""),
            }
            self._condition.notify_all()
        self._notify_change(key)

    @staticmethod
    def _copy_activity_blocks(item: object) -> list[dict]:
        if not isinstance(item, dict):
            return []
        blocks = item.get("activity_blocks")
        return [dict(block) for block in blocks if isinstance(block, dict)] if isinstance(blocks, list) else []

    @staticmethod
    def _copy_media_chunks(item: object) -> list[dict]:
        if not isinstance(item, dict):
            return []
        chunks = item.get("media_chunks")
        return [dict(chunk) for chunk in chunks if isinstance(chunk, dict)] if isinstance(chunks, list) else []

    def update_activity(
        self,
        graph_id: str,
        node_id: str,
        block: dict,
        *,
        trace_id: str = "",
        event: dict | None = None,
    ) -> None:
        key = self._key(graph_id, node_id)
        if not key[1] or not isinstance(block, dict):
            return
        block_id = str(block.get("id") or "").strip()
        block_type = str(block.get("type") or "").strip().lower()
        if not block_id or not block_type:
            raise ValueError("live activity block requires id and type")
        now = time.time()
        with self._condition:
            version = int(self._versions.get(key) or 0) + 1
            self._versions[key] = version
            current = self._items.get(key) if isinstance(self._items.get(key), dict) else {}
            blocks = self._copy_activity_blocks(current)
            next_block = compact_live_event(block)
            completed_update = update_completed_activity(current, block_id, next_block)
            replaced = False
            for index, existing in enumerate(blocks):
                if str(existing.get("id") or "").strip() == block_id:
                    blocks[index] = merge_activity(existing, next_block)
                    replaced = True
                    break
            if not replaced and completed_update is None:
                blocks.append(next_block)
            blocks = blocks[-MAX_LIVE_ACTIVITY_BLOCKS:]
            self._items[key] = {
                **current,
                "text": str((current or {}).get("text") or ""),
                "thinking_text": str((current or {}).get("thinking_text") or ""),
                "live_delta": "",
                "thinking_delta": "",
                "snapshot_required": False,
                "activity_blocks": blocks,
                "activity_blocks_changed": True,
                "media_chunks": self._copy_media_chunks(current),
                "trace_id": str(trace_id or (current or {}).get("trace_id") or ""),
                "updated_at": now,
                "is_streaming": True,
                "version": version,
                "event_type": str((event or {}).get("type") or "live_activity"),
                "event": compact_live_event(event),
                "interactive_session_id": str((current or {}).get("interactive_session_id") or ""),
                **(completed_update or {}),
            }
            self._condition.notify_all()
        self._notify_change(key)

    def remove_activity(
        self,
        graph_id: str,
        node_id: str,
        block_id: str,
        *,
        trace_id: str = "",
        event: dict | None = None,
    ) -> None:
        key = self._key(graph_id, node_id)
        normalized_block_id = str(block_id or "").strip()
        if not key[1] or not normalized_block_id:
            return
        now = time.time()
        with self._condition:
            current = self._items.get(key) if isinstance(self._items.get(key), dict) else {}
            blocks = self._copy_activity_blocks(current)
            remaining = [
                block
                for block in blocks
                if str(block.get("id") or "").strip() != normalized_block_id
            ]
            completed_update = update_completed_activity(current, normalized_block_id, None)
            if len(remaining) == len(blocks) and completed_update is None:
                return
            version = int(self._versions.get(key) or 0) + 1
            self._versions[key] = version
            self._items[key] = {
                **current,
                "text": str((current or {}).get("text") or ""),
                "thinking_text": str((current or {}).get("thinking_text") or ""),
                "live_delta": "",
                "thinking_delta": "",
                "snapshot_required": False,
                "activity_blocks": remaining,
                "activity_blocks_changed": True,
                "media_chunks": self._copy_media_chunks(current),
                "trace_id": str(trace_id or (current or {}).get("trace_id") or ""),
                "updated_at": now,
                "is_streaming": True,
                "version": version,
                "event_type": str((event or {}).get("type") or "live_activity_removed"),
                "event": compact_live_event(event),
                "interactive_session_id": str((current or {}).get("interactive_session_id") or ""),
                **(completed_update or {}),
            }
            self._condition.notify_all()
        self._notify_change(key)

    def publish_event(
        self,
        graph_id: str,
        node_id: str,
        event_type: str,
        event: dict | None = None,
        *,
        trace_id: str = "",
    ) -> None:
        key = self._key(graph_id, node_id)
        if not key[1]:
            return
        now = time.time()
        with self._condition:
            version = int(self._versions.get(key) or 0) + 1
            current = self._items.get(key) if isinstance(self._items.get(key), dict) else {}
            self._versions[key] = version
            event_type_lower = str(event_type or "").strip().lower()
            media_chunks = self._copy_media_chunks(current)
            compact_event = compact_live_event(event)
            if event_type_lower == "audio_stream_start":
                media_chunks = [compact_event]
            elif event_type_lower in {"audio_stream_chunk", "audio_stream_end"}:
                starts = [item for item in media_chunks if str(item.get("type") or "").lower() == "audio_stream_start"][-1:]
                tail = [item for item in media_chunks if str(item.get("type") or "").lower() != "audio_stream_start"]
                media_chunks = [*starts, *tail[-(MAX_LIVE_MEDIA_CHUNKS - 2):], compact_event]
            # Persist the session_id when stdin_ready fires; clear it on stdin_closed
            # or node_message_done. This avoids a race where a subsequent update()
            # overwrites the transient event before the SSE client sees it.
            if event_type_lower == "stdin_ready":
                persistent_session = str((event or {}).get("session_id") or "")
            elif event_type_lower in {"stdin_closed", "node_message_done"}:
                persistent_session = ""
            else:
                persistent_session = str((current or {}).get("interactive_session_id") or "")
            self._items[key] = {
                **current,
                "text": str((current or {}).get("text") or ""),
                "thinking_text": str((current or {}).get("thinking_text") or ""),
                "live_delta": "",
                "thinking_delta": "",
                "snapshot_required": False,
                "activity_blocks": self._copy_activity_blocks(current),
                "activity_blocks_changed": False,
                "media_chunks": media_chunks,
                "trace_id": str(trace_id or (current or {}).get("trace_id") or ""),
                "updated_at": now,
                "is_streaming": bool((current or {}).get("is_streaming")),
                "version": version,
                "event_type": str(event_type or "").strip(),
                "event": compact_event,
                "interactive_session_id": persistent_session,
                **(start_response(current, event or {}) if event_type_lower == NODE_RESPONSE_STARTED else {}),
                **(commit_assistant_message(current, event or {}) if event_type_lower == "node_assistant_message_committed" else {}),
            }
            self._condition.notify_all()
        self._notify_change(key)

    def publish_completion_event(
        self,
        graph_id: str,
        node_id: str,
        event_type: str,
        event: dict | None = None,
        *,
        trace_id: str = "",
    ) -> None:
        key = self._key(graph_id, node_id)
        if not key[1]:
            return
        now = time.time()
        with self._condition:
            version = int(self._versions.get(key) or 0) + 1
            current = self._items.get(key) if isinstance(self._items.get(key), dict) else {}
            self._versions[key] = version
            self._items[key] = {
                "text": "",
                "thinking_text": "",
                "live_delta": "",
                "thinking_delta": "",
                "snapshot_required": False,
                "activity_blocks": [],
                "activity_blocks_changed": True,
                "media_chunks": self._copy_media_chunks(current),
                "trace_id": str(trace_id or (current or {}).get("trace_id") or ""),
                "updated_at": now,
                "is_streaming": False,
                "version": version,
                "event_type": str(event_type or "").strip(),
                "event": compact_live_event(event),
                "interactive_session_id": "",
            }
            self._condition.notify_all()
        self._notify_change(key)

    def clear(self, graph_id: str, node_id: str) -> None:
        key = self._key(graph_id, node_id)
        with self._condition:
            if key not in self._items:
                return
            version = int(self._versions.get(key) or 0) + 1
            self._versions[key] = version
            self._items.pop(key, None)
            self._condition.notify_all()
        self._notify_change(key)

    def _notify_change(self, key: tuple[str, str]) -> None:
        if not callable(self._on_change):
            return
        self._on_change(key[0], key[1], self.get(key[0], key[1]))

    def get(self, graph_id: str, node_id: str) -> dict:
        key = self._key(graph_id, node_id)
        with self._lock:
            item = self._items.get(key)
            if isinstance(item, dict):
                return dict(item)
            version = int(self._versions.get(key) or 0)
            return {"version": version} if version > 0 else {}

    def wait_for_change(self, graph_id: str, node_id: str, last_version: int, timeout: float = 15.0) -> dict:
        key = self._key(graph_id, node_id)
        deadline = time.monotonic() + max(0.1, float(timeout or 0.1))
        with self._condition:
            while int(self._versions.get(key) or 0) <= int(last_version or 0):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._condition.wait(timeout=remaining)
            item = self._items.get(key)
            version = int(self._versions.get(key) or 0)
            if isinstance(item, dict):
                return dict(item)
            return {"version": version, "text": "", "is_streaming": False}
