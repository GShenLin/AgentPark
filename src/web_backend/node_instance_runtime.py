import json
import math
import os
import time

from fastapi import Request

from src.clock_config import build_clock_interval_fields, parse_clock_interval_seconds
from src.console_interactive_sessions import send_console_interactive_input

from . import node_runtime
from .acp_access import require_acp_selection_access
from src.node_storage import runtime_paths
from .channel_api import call_channel_http
from src.node_storage.node_state_machine import parse_node_state
from .service_host import HostBoundService
from .shared import (
    HTTPException,
    _read_json_dict,
    _cancel_node_work,
    _set_node_config_last_message,
    _set_node_config_last_output,
    _touch_node_config_last_run_at,
    _update_node_config_state,
    _write_json_dict,
    _resume_node_config_with_held_outputs,
    envelope_preview,
    envelope_text,
    normalize_envelope,
)
from src.node_storage.node_memory_store import current_node_memory_paths
from src.node_storage.node_memory_store import delete_node_memory_record
from src.node_storage.node_memory_store import delete_node_memory_turn
from src.node_storage.node_memory_store import load_latest_node_memory_turn
from src.node_storage.node_memory_store import load_node_conversation
from src.node_storage.node_memory_store import load_recent_node_memory_records
from src.node_storage.node_memory_markdown import render_memory_markdown
from src.node_storage.node_memory_store import read_node_memory_text
from src.node_storage.node_memory_store import restore_node_memory_records
from .node_live_payload import build_live_output_payload
from .node_live_responses import response_payload
from src.node_storage.node_execution_context import bind_node_storage_context, resolve_node_storage_paths
from src.node_storage.node_session_store import DEFAULT_SESSION_ID, live_target, resolve_implicit_session
from src.node_storage.node_session_turns import inflight_sessions, session_state
from .node_open_diagnostics import checkpoint


def _copy_live_activity_blocks(item: object) -> list[dict]:
    if not isinstance(item, dict):
        return []
    blocks = item.get("activity_blocks")
    return [dict(block) for block in blocks if isinstance(block, dict)] if isinstance(blocks, list) else []


def _copy_live_media_chunks(item: object) -> list[dict]:
    if not isinstance(item, dict):
        return []
    chunks = item.get("media_chunks")
    return [dict(chunk) for chunk in chunks if isinstance(chunk, dict)] if isinstance(chunks, list) else []


def _memory_role(record: dict) -> str:
    return str(record.get("role") or "").strip().lower()


def _select_latest_turn_records(records: list[dict], history_mode: str) -> list[dict]:
    final_response_index = -1
    for index in range(len(records) - 1, -1, -1):
        if _memory_role(records[index]) in {"assistant", "agent", "system"}:
            final_response_index = index
            break

    visible: list[dict] = []
    for index, record in enumerate(records):
        if bool(record.get("_deferred")):
            continue
        role = _memory_role(record)
        if role in {"user", "human"} or index == final_response_index:
            visible.append(record)
            continue
        if history_mode == "latest_turn_progress" and (final_response_index < 0 or index < final_response_index):
            visible.append(record)
            continue
        if history_mode == "latest_turn_metadata" and final_response_index >= 0 and index > final_response_index:
            visible.append(record)
    return visible


def _latest_turn_progress_summary(records: list[dict]) -> dict[str, int]:
    turn_start = -1
    for index in range(len(records) - 1, -1, -1):
        if _memory_role(records[index]) in {"user", "human"}:
            turn_start = index
            break
    turn_records = records[turn_start:] if turn_start >= 0 else []
    final_response_index = -1
    for index in range(len(turn_records) - 1, 0, -1):
        if _memory_role(turn_records[index]) in {"assistant", "agent", "system"}:
            final_response_index = index
            break
    progress_end = final_response_index if final_response_index >= 0 else len(turn_records)
    visible_records = turn_records[1:progress_end]
    tool_count = 0
    for record in visible_records:
        parts = record.get("parts")
        if not isinstance(parts, list):
            continue
        tool_count += sum(
            1
            for part in parts
            if isinstance(part, dict) and str(part.get("type") or "").strip() == "tool_call"
        )
    return {"item_count": len(visible_records), "tool_count": tool_count}


class NodeInstanceRuntime(HostBoundService):
    def _control_clock_node(self, config_path: str, cfg: dict, action: str) -> dict:
        interval_seconds = parse_clock_interval_seconds(cfg)
        if interval_seconds <= 0:
            raise HTTPException(status_code=400, detail="clock interval must be greater than 0")

        now_ts = time.time()
        next_cfg = dict(cfg)
        next_cfg.update(build_clock_interval_fields(next_cfg))
        if action == "start":
            current_state = parse_node_state(next_cfg.get("state"))
            if current_state == "stop":
                remaining_raw = next_cfg.get("_clock_remaining_seconds")
                try:
                    remaining_seconds = int(float(remaining_raw))
                except Exception:
                    remaining_seconds = 0
                if remaining_seconds <= 0:
                    remaining_seconds = interval_seconds
            else:
                remaining_seconds = interval_seconds
                next_cfg["_clock_trigger_count"] = 0
            next_cfg["_clock_running"] = True
            next_cfg["_clock_remaining_seconds"] = remaining_seconds
            next_cfg["_clock_next_fire_at"] = now_ts + float(remaining_seconds)
            next_cfg["state"] = "working"
            next_cfg["last_message"] = f"Working: {remaining_seconds}s"
        elif action == "stop":
            next_fire_at_raw = next_cfg.get("_clock_next_fire_at")
            try:
                next_fire_at = float(next_fire_at_raw)
            except Exception:
                next_fire_at = now_ts + float(interval_seconds)
            remaining_seconds = max(0, int(math.ceil(next_fire_at - now_ts)))
            next_cfg["_clock_running"] = False
            next_cfg["_clock_remaining_seconds"] = remaining_seconds
            next_cfg["_clock_next_fire_at"] = None
            next_cfg["state"] = "stop"
            next_cfg["last_message"] = f"Paused: {remaining_seconds}s" if remaining_seconds > 0 else "Paused"
        else:
            raise HTTPException(status_code=400, detail="unsupported clock action")

        if not _write_json_dict(config_path, next_cfg):
            raise HTTPException(status_code=500, detail="failed to write node config")
        return {"ok": True, "state": parse_node_state(next_cfg.get("state")), "config": next_cfg}

    def run_node(self, payload: dict, request: Request = None):
        node_id = (payload or {}).get("node_id")
        message = (payload or {}).get("input")
        context = (payload or {}).get("context")
        if not isinstance(node_id, str) or not node_id.strip():
            raise HTTPException(status_code=400, detail="node_id is required")
        if message is None:
            raise HTTPException(status_code=400, detail="input is required")
        if context is not None and not isinstance(context, dict):
            raise HTTPException(status_code=400, detail="context must be object")
        context = dict(context or {})
        require_acp_selection_access(context, request)
        context.update(
            {
                key.removeprefix("_"): value
                for key, value in self.core.access_api.message_access_metadata(request).items()
            }
        )
        message = normalize_envelope(message, default_role="user")
        message_full = envelope_text(message).strip()
        message_preview = envelope_preview(message)

        try:
            node_config_path = None
            if context:
                graph_id = context.get("graph_id")
                node_instance_id = context.get("node_instance_id")
                if isinstance(graph_id, str) and graph_id.strip() and isinstance(node_instance_id, str) and node_instance_id.strip():
                    safe_graph_id = self.graph_runtime._sanitize_graph_id(graph_id)
                    safe_node_instance_id = self.graph_runtime._sanitize_node_id(node_instance_id)
                    self.core.node_ops.require_node_visible(safe_node_instance_id, safe_graph_id, request)
                    node_config_path = self.graph_runtime._node_config_path(safe_node_instance_id, safe_graph_id)
                    if node_config_path and os.path.exists(node_config_path):
                        current = _read_json_dict(node_config_path)
                        require_acp_selection_access(current, request)
                        if bool((current or {}).get("_delete_requested")):
                            raise HTTPException(status_code=409, detail="node is being deleted")
                        if isinstance(current, dict):
                            self.graph_runtime._inject_node_config_into_context(context, current)
                        bind_node_storage_context(context, node_config_path)
                        _set_node_config_last_message(node_config_path, message_full or message_preview)
            routed = node_runtime._run_node_logic_with_routes(runtime_paths._get_nodes_dir(), node_id, message, context)
            output = str((routed or {}).get("text") or "")
            output_message = normalize_envelope((routed or {}).get("message"), default_role="assistant")
            if isinstance(node_config_path, str) and node_config_path:
                output_full = envelope_text(output_message).strip()
                final_message = output_full or message_full or envelope_preview(output_message) or message_preview
                _set_node_config_last_output(
                    node_config_path,
                    final_message,
                    output_message,
                )
                _touch_node_config_last_run_at(node_config_path)
            return {"output": output, "message": output_message}
        except HTTPException:
            raise
        except Exception as e:
            raise HTTPException(status_code=500, detail=str(e))

    def get_node_instance_memory(
        self,
        node_id: str,
        max_chars: int | None = 20000,
        graph_id: str = "",
        messages_limit: int | None = 400,
        history_mode: str = "recent",
        turn_id: str = "",
    ):
        checkpoint("memory_handler_enter")
        safe_graph_id = self.graph_runtime._sanitize_graph_id(graph_id)
        safe_node_id = self.graph_runtime._resolve_existing_node_id(safe_graph_id, node_id)
        config_path = self.graph_runtime._node_config_path(safe_node_id, safe_graph_id)
        memory_path = self.graph_runtime._node_memory_path(safe_node_id, safe_graph_id)
        messages_path = self.graph_runtime._node_messages_path(safe_node_id, safe_graph_id)
        session_id = resolve_implicit_session(config_path)["id"] if config_path else DEFAULT_SESSION_ID
        if session_id != DEFAULT_SESSION_ID:
            paths = resolve_node_storage_paths(config_path, session_id)
            memory_path, messages_path = paths["memory_path"], paths["messages_path"]
        checkpoint("memory_paths_resolved")
        return self.get_node_instance_memory_from_paths(
            config_path,
            memory_path,
            messages_path,
            safe_graph_id,
            safe_node_id,
            max_chars=max_chars,
            messages_limit=messages_limit,
            history_mode=history_mode,
            turn_id=turn_id,
            session_id=session_id,
        )

    def get_node_instance_memory_from_paths(
        self,
        config_path: str,
        memory_path: str,
        messages_path: str,
        graph_id: str,
        node_id: str,
        max_chars: int | None = 20000,
        messages_limit: int | None = 400,
        history_mode: str = "recent",
        turn_id: str = "",
        session_id: str = DEFAULT_SESSION_ID,
    ):
        cfg = _read_json_dict(config_path) if isinstance(config_path, str) and config_path and os.path.exists(config_path) else {}
        checkpoint("memory_config_read")
        if not isinstance(cfg, dict) or not cfg:
            raise HTTPException(status_code=404, detail="node instance not found")
        if bool(cfg.get("_delete_requested")):
            raise HTTPException(status_code=409, detail="node is being deleted")
        state = session_state(cfg, session_id)
        turns = inflight_sessions(cfg)
        other_session_active = bool(turns) and session_id not in turns
        safe_history_mode = str(history_mode or "recent").strip().lower()
        lazy_turn_modes = {"latest_turn", "latest_turn_progress", "latest_turn_metadata"}
        if safe_history_mode not in {"recent", "all", "conversation", "turn_details", *lazy_turn_modes}:
            raise HTTPException(
                status_code=400,
                detail=(
                    "history_mode must be 'recent', 'all', 'latest_turn', "
                    "'latest_turn_progress', 'latest_turn_metadata', 'conversation', or 'turn_details'"
                ),
            )
        if (safe_history_mode == "turn_details") != bool(turn_id):
            raise HTTPException(status_code=400, detail="turn_id is required only for turn_details")
        if safe_history_mode in {"conversation", "turn_details"}:
            try:
                records = load_node_conversation(
                    memory_path, messages_path,
                    running=state == "working",
                    turn_id=turn_id,
                )
            except KeyError:
                raise HTTPException(status_code=404, detail="conversation turn not found")
            history_complete = safe_history_mode == "conversation"
            # Structured chat does not need a duplicate Markdown representation.
            text = ""
            checkpoint("memory_conversation_read", records=len(records))
        elif safe_history_mode in lazy_turn_modes:
            common_roles = {"user", "human", "assistant", "agent", "system", "tool", "voice"}
            materialize_roles = set(common_roles)
            if safe_history_mode == "latest_turn_progress":
                materialize_roles.add("assistant_progress")
            elif safe_history_mode == "latest_turn_metadata":
                materialize_roles.add("metadata")
            latest_turn_records, history_complete = load_latest_node_memory_turn(
                memory_path,
                messages_path,
                materialize_roles=materialize_roles,
            )
            checkpoint("memory_records_read", records=len(latest_turn_records))
            records = _select_latest_turn_records(latest_turn_records, safe_history_mode)
            text = render_memory_markdown(records)
            if max_chars is not None:
                text = text[-max(0, int(max_chars)):]
            checkpoint("memory_markdown_built", text_chars=len(text))
        else:
            effective_limit = None if safe_history_mode == "all" else messages_limit
            records = load_recent_node_memory_records(memory_path, messages_path, limit=effective_limit)
            history_complete = effective_limit is None or len(records) < max(0, int(effective_limit))
            text = read_node_memory_text(memory_path, messages_path, max_chars=max_chars)
            checkpoint("memory_history_read", records=len(records), text_chars=len(text))
        messages = [normalize_envelope(item, default_role="assistant") for item in records]
        for message, record in zip(messages, records):
            if "turn_summary" in record:
                message["turn_summary"] = record["turn_summary"]
        progress_summary = _latest_turn_progress_summary(
            latest_turn_records if safe_history_mode in lazy_turn_modes else records
        )
        current_paths = current_node_memory_paths(memory_path, messages_path)
        live_store, live_key = live_target(self.core, node_id, session_id)
        live = live_store.get(graph_id, live_key) or {}
        checkpoint("memory_payload_ready", messages=len(messages), live_chars=len(str(live.get("text") or "")))
        return {
            "memory_path": current_paths.get("memory_path") or memory_path,
            "messages_path": current_paths.get("messages_path") or messages_path,
            "text": text,
            "messages": messages,
            "history_complete": history_complete,
            "latest_turn_progress_loaded": safe_history_mode in {"all", "recent", "latest_turn_progress"},
            "latest_turn_metadata_loaded": safe_history_mode in {"all", "recent", "latest_turn_metadata"},
            "latest_turn_progress_summary": progress_summary,
            "state": state,
            "last_message": str(cfg.get("last_message") or "") if session_id == DEFAULT_SESSION_ID and not other_session_active else "",
            **response_payload(live),
            "live_message": str(live.get("text") or ""),
            "thinking_message": str(live.get("thinking_text") or ""),
            "live_version": int(live.get("version") or 0),
            "activity_blocks": _copy_live_activity_blocks(live),
            "media_chunks": _copy_live_media_chunks(live),
        }

    def delete_node_instance_memory_message(self, node_id: str, message_id: str, graph_id: str = ""):
        safe_graph_id = self.graph_runtime._sanitize_graph_id(graph_id)
        safe_node_id = self.graph_runtime._resolve_existing_node_id(safe_graph_id, node_id)
        return self.delete_node_instance_memory_message_from_paths(
            self.graph_runtime._node_config_path(safe_node_id, safe_graph_id),
            self.graph_runtime._node_memory_path(safe_node_id, safe_graph_id),
            self.graph_runtime._node_messages_path(safe_node_id, safe_graph_id),
            safe_graph_id,
            safe_node_id,
            message_id,
        )

    def delete_node_instance_memory_messages(self, node_id: str, payload: dict, graph_id: str = ""):
        safe_graph_id = self.graph_runtime._sanitize_graph_id(graph_id)
        safe_node_id = self.graph_runtime._resolve_existing_node_id(safe_graph_id, node_id)
        raw_ids = (payload or {}).get("message_ids") if isinstance(payload, dict) else None
        if not isinstance(raw_ids, list):
            raise HTTPException(status_code=400, detail="message_ids must be a list")
        message_ids = list(dict.fromkeys(str(item or "").strip() for item in raw_ids if str(item or "").strip()))
        if not message_ids:
            raise HTTPException(status_code=400, detail="message_ids is required")

        config_path = self.graph_runtime._node_config_path(safe_node_id, safe_graph_id)
        memory_path = self.graph_runtime._node_memory_path(safe_node_id, safe_graph_id)
        messages_path = self.graph_runtime._node_messages_path(safe_node_id, safe_graph_id)
        cfg = _read_json_dict(config_path) if os.path.exists(config_path) else {}
        if not isinstance(cfg, dict) or not cfg:
            raise HTTPException(status_code=404, detail="node instance not found")
        if bool(cfg.get("_delete_requested")):
            raise HTTPException(status_code=409, detail="node is being deleted")

        deleted = 0
        deleted_records = []
        try:
            for message_id in message_ids:
                result = delete_node_memory_record(memory_path, messages_path, message_id, capture_deleted=True)
                deleted += int((result or {}).get("deleted") or 0)
                deleted_records.extend(list((result or {}).get("records") or []))
        except Exception:
            if deleted_records:
                restore_node_memory_records(memory_path, messages_path, deleted_records)
            raise

        undo_token = ""
        if deleted_records:
            from .deletion_undo_store import deletion_undo_store

            undo_entry = deletion_undo_store.begin(
                "delete_dialogue",
                {"graph_id": safe_graph_id, "node_id": safe_node_id, "message_ids": message_ids},
            )
            if undo_entry is not None:
                node_dir = self.graph_runtime._node_dir(safe_graph_id, safe_node_id)
                portable_records = []
                for snapshot in deleted_records:
                    messages_file = str(snapshot.get("messages_path") or "")
                    memory_file = str(snapshot.get("memory_path") or "")
                    if not self.graph_runtime._is_safe_subdir(node_dir, messages_file):
                        continue
                    portable_records.append(
                        {
                            "messages_path": os.path.relpath(messages_file, node_dir),
                            "memory_path": os.path.relpath(memory_file, node_dir) if memory_file else "",
                            "records": list(snapshot.get("records") or []),
                        }
                    )
                deletion_undo_store.write_json(undo_entry, "records.json", portable_records)
                undo_token = deletion_undo_store.commit(undo_entry)
        return {
            "ok": True,
            "deleted": deleted,
            "message_ids": message_ids,
            "undo_token": undo_token or None,
        }

    def delete_node_instance_memory_turn(self, node_id: str, payload: dict, graph_id: str = ""):
        safe_graph_id = self.graph_runtime._sanitize_graph_id(graph_id)
        safe_node_id = self.graph_runtime._resolve_existing_node_id(safe_graph_id, node_id)
        user_message_id = str((payload or {}).get("user_message_id") or "").strip() if isinstance(payload, dict) else ""
        if not user_message_id:
            raise HTTPException(status_code=400, detail="user_message_id is required")

        config_path = self.graph_runtime._node_config_path(safe_node_id, safe_graph_id)
        memory_path = self.graph_runtime._node_memory_path(safe_node_id, safe_graph_id)
        messages_path = self.graph_runtime._node_messages_path(safe_node_id, safe_graph_id)
        cfg = _read_json_dict(config_path) if os.path.exists(config_path) else {}
        if not isinstance(cfg, dict) or not cfg:
            raise HTTPException(status_code=404, detail="node instance not found")
        if bool(cfg.get("_delete_requested")):
            raise HTTPException(status_code=409, detail="node is being deleted")

        result = delete_node_memory_turn(
            memory_path,
            messages_path,
            user_message_id,
            capture_deleted=True,
        )
        deleted_records = list((result or {}).get("records") or [])
        if not deleted_records:
            raise HTTPException(status_code=404, detail="user turn not found")

        undo_token = ""
        from .deletion_undo_store import deletion_undo_store

        undo_entry = deletion_undo_store.begin(
            "delete_dialogue",
            {
                "graph_id": safe_graph_id,
                "node_id": safe_node_id,
                "message_ids": list((result or {}).get("message_ids") or []),
                "user_message_id": user_message_id,
                "scope": "turn",
            },
        )
        if undo_entry is not None:
            node_dir = self.graph_runtime._node_dir(safe_graph_id, safe_node_id)
            portable_records = []
            for snapshot in deleted_records:
                messages_file = str(snapshot.get("messages_path") or "")
                memory_file = str(snapshot.get("memory_path") or "")
                if not self.graph_runtime._is_safe_subdir(node_dir, messages_file):
                    continue
                if memory_file and not self.graph_runtime._is_safe_subdir(node_dir, memory_file):
                    continue
                portable_records.append(
                    {
                        "messages_path": os.path.relpath(messages_file, node_dir),
                        "memory_path": os.path.relpath(memory_file, node_dir) if memory_file else "",
                        "records": list(snapshot.get("records") or []),
                    }
                )
            deletion_undo_store.write_json(undo_entry, "records.json", portable_records)
            undo_token = deletion_undo_store.commit(undo_entry)
        return {
            "ok": True,
            "deleted": int((result or {}).get("deleted") or 0),
            "message_ids": list((result or {}).get("message_ids") or []),
            "user_message_id": user_message_id,
            "undo_token": undo_token or None,
        }

    def delete_node_instance_memory_message_from_paths(
        self,
        config_path: str,
        memory_path: str,
        messages_path: str,
        graph_id: str,
        node_id: str,
        message_id: str,
    ):
        safe_graph_id = self.graph_runtime._sanitize_graph_id(graph_id)
        safe_node_id = self.graph_runtime._sanitize_node_id(node_id)
        safe_message_id = str(message_id or "").strip()
        if not safe_message_id:
            raise HTTPException(status_code=400, detail="message id is required")
        cfg = _read_json_dict(config_path) if isinstance(config_path, str) and config_path and os.path.exists(config_path) else {}
        if not isinstance(cfg, dict) or not cfg:
            raise HTTPException(status_code=404, detail="node instance not found")
        if bool(cfg.get("_delete_requested")):
            raise HTTPException(status_code=409, detail="node is being deleted")
        from .deletion_undo_store import deletion_undo_store

        result = delete_node_memory_record(memory_path, messages_path, safe_message_id, capture_deleted=True)
        deleted_records = list((result or {}).get("records") or [])
        undo_token = ""
        if deleted_records:
            undo_entry = deletion_undo_store.begin(
                "delete_dialogue",
                {
                    "graph_id": safe_graph_id,
                    "node_id": safe_node_id,
                    "message_ids": [safe_message_id],
                },
            )
            if undo_entry is not None:
                node_dir = self.graph_runtime._node_dir(safe_graph_id, safe_node_id)
                portable_records = []
                for snapshot in deleted_records:
                    messages_file = str(snapshot.get("messages_path") or "")
                    memory_file = str(snapshot.get("memory_path") or "")
                    if not self.graph_runtime._is_safe_subdir(node_dir, messages_file):
                        continue
                    if memory_file and not self.graph_runtime._is_safe_subdir(node_dir, memory_file):
                        continue
                    portable_records.append(
                        {
                            "messages_path": os.path.relpath(messages_file, node_dir),
                            "memory_path": os.path.relpath(memory_file, node_dir) if memory_file else "",
                            "records": list(snapshot.get("records") or []),
                        }
                    )
                deletion_undo_store.write_json(undo_entry, "records.json", portable_records)
                undo_token = deletion_undo_store.commit(undo_entry)
        return {
            "ok": True,
            "deleted": int((result or {}).get("deleted") or 0),
            "message_id": safe_message_id,
            "undo_token": undo_token or None,
        }

    def get_node_instance_live(self, node_id: str, graph_id: str = ""):
        checkpoint("live_handler_enter")
        safe_graph_id = self.graph_runtime._sanitize_graph_id(graph_id)
        safe_node_id = self.graph_runtime._resolve_existing_node_id(safe_graph_id, node_id)
        config_path = self.graph_runtime._node_config_path(safe_node_id, safe_graph_id)
        cfg = _read_json_dict(config_path) if isinstance(config_path, str) and config_path and os.path.exists(config_path) else {}
        checkpoint("live_config_read")
        if not isinstance(cfg, dict) or not cfg:
            raise HTTPException(status_code=404, detail="node instance not found")
        if bool(cfg.get("_delete_requested")):
            raise HTTPException(status_code=409, detail="node is being deleted")
        session_id = resolve_implicit_session(config_path)["id"]
        store, key = live_target(self.core, safe_node_id, session_id)
        live = store.get(safe_graph_id, key) or {}
        payload = build_live_output_payload(safe_graph_id, safe_node_id, live, snapshot=True)
        checkpoint("live_payload_ready", live_chars=len(payload.get("live_message", "")))
        return payload

    def set_node_instance_state(self, node_id: str, payload: dict, graph_id: str = ""):
        safe_graph_id = self.graph_runtime._sanitize_graph_id(graph_id)
        safe_node_id = self.graph_runtime._resolve_existing_node_id(safe_graph_id, node_id)
        config_path = self.graph_runtime._node_config_path(safe_node_id, safe_graph_id)
        if not config_path or not os.path.exists(config_path):
            raise HTTPException(status_code=404, detail="node instance not found")
        current = _read_json_dict(config_path)
        if bool((current or {}).get("_delete_requested")):
            raise HTTPException(status_code=409, detail="node is being deleted")
        mapped = parse_node_state((payload or {}).get("state"))
        released_groups = _resume_node_config_with_held_outputs(config_path) if mapped == "idle" else []
        if mapped != "idle":
            _update_node_config_state(config_path, mapped)
        self.graph_runtime._log_graph_event(safe_graph_id, "node_state_set", node_id=safe_node_id, state=mapped)
        if mapped == "idle":
            released_tasks = 0
            for group in released_groups:
                tasks = group.get("tasks")
                if not isinstance(tasks, list):
                    continue
                trace_id = str(group.get("trace_id") or "").strip()
                from_node = str(group.get("from_node") or safe_node_id).strip() or safe_node_id
                visited = group.get("next_visited")
                next_visited = [str(item) for item in visited if item is not None][-50:] if isinstance(visited, list) else [safe_node_id]
                released_tasks += self.graph_runtime._enqueue_graph_tasks(
                    tasks,
                    safe_graph_id,
                    from_node,
                    trace_id,
                    next_visited,
                )
            if released_groups:
                self.graph_runtime._log_graph_event(
                    safe_graph_id,
                    "propagation_resumed",
                    node_id=safe_node_id,
                    held_output_count=len(released_groups),
                    released_task_count=released_tasks,
                )
            self.graph_runtime._ensure_graph_runner(safe_graph_id)
            self.graph_runtime._wake_graph_runner(safe_graph_id)
        else:
            released_groups = []
            released_tasks = 0
        return {
            "ok": True,
            "state": mapped,
            "released_output_count": len(released_groups),
            "released_task_count": released_tasks,
        }

    def control_node_instance(self, node_id: str, payload: dict, graph_id: str = ""):
        safe_graph_id = self.graph_runtime._sanitize_graph_id(graph_id)
        safe_node_id = self.graph_runtime._resolve_existing_node_id(safe_graph_id, node_id)
        config_path = self.graph_runtime._node_config_path(safe_node_id, safe_graph_id)
        if not config_path or not os.path.exists(config_path):
            raise HTTPException(status_code=404, detail="node instance not found")
        cfg = _read_json_dict(config_path)
        payload = payload if isinstance(payload, dict) else {}
        if not isinstance(cfg, dict) or not cfg:
            raise HTTPException(status_code=404, detail="node instance not found")
        if bool(cfg.get("_delete_requested")):
            raise HTTPException(status_code=409, detail="node is being deleted")

        action = str((payload or {}).get("action") or "").strip().lower()
        type_id = str(cfg.get("type_id") or "").strip()
        if type_id == "channel_receiver_node":
            return call_channel_http(self.core.channel_service.control_receiver, safe_graph_id, safe_node_id, payload)
        if type_id == "console_command_node" and action == "send_input":
            # 处理控制台命令节点交互式输入
            session_id = str((payload or {}).get("session_id") or "").strip()
            text = str((payload or {}).get("text") or "")
            send_eof = bool((payload or {}).get("send_eof"))
            send_ctrl_c = bool((payload or {}).get("send_ctrl_c"))
            append_newline = bool((payload or {}).get("append_newline"))
            ok = send_console_interactive_input(
                session_id,
                text,
                send_eof=send_eof,
                send_ctrl_c=send_ctrl_c,
                append_newline=append_newline,
            )
            if not ok:
                raise HTTPException(status_code=404, detail="interactive session not found or process exited")
            return {"ok": True}
        if action == "stop_tool_call":
            call_id = str((payload or {}).get("call_id") or "").strip()
            reason = str((payload or {}).get("reason") or "").strip()
            if not call_id:
                raise HTTPException(status_code=400, detail="call_id is required")
            if type_id == "agent_node":
                stopped = self.core.tool_call_cancellations.request(config_path, call_id, reason=reason)
                if not stopped:
                    raise HTTPException(status_code=409, detail="tool call is not active")
                self.graph_runtime._log_graph_event(
                    safe_graph_id,
                    "tool_call_stop_requested",
                    node_id=safe_node_id,
                    node_type_id=type_id,
                    call_id=call_id,
                    reason=reason or None,
                )
                return {"ok": True, "state": parse_node_state(cfg.get("state")), "call_id": call_id}
            if type_id in {
                "acp_agent_node",
                "deepseek_harness_node",
                "opencode_node",
                "minimax_code_node",
                "gemini_cli_node",
            }:
                from src.harness.acp_tool_cancellation import (
                    AcpToolCancelNotActiveError,
                    AcpToolCancelUnsupportedError,
                    AcpToolCancellationRegistry,
                )

                try:
                    cancel_info = AcpToolCancellationRegistry.instance().request_cancel(
                        config_path, call_id, reason=reason,
                    )
                except AcpToolCancelUnsupportedError as exc:
                    raise HTTPException(status_code=400, detail=str(exc)) from exc
                except AcpToolCancelNotActiveError as exc:
                    raise HTTPException(status_code=409, detail=str(exc)) from exc
                self.graph_runtime._log_graph_event(
                    safe_graph_id,
                    "tool_call_stop_requested",
                    node_id=safe_node_id,
                    node_type_id=type_id,
                    call_id=call_id,
                    reason=reason or None,
                    protocol_version=cancel_info.get("protocol_version"),
                )
                return {"ok": True, "state": parse_node_state(cfg.get("state")), "call_id": call_id}
            raise HTTPException(
                status_code=400,
                detail=(
                    f"节点类型 {type_id or 'unknown'} 不支持取消单个工具调用"
                    "（仅内置 agent_node 与支持 ACP v2 tool_call/cancel 的 ACP 节点支持）；"
                    "请使用节点级「停止」中断当前轮次。"
                ),
            )
        if type_id != "clock_node" and action == "stop":
            result = _cancel_node_work(config_path)
            active_cancelled = self.core.node_cancellations.request(config_path)
            self.graph_runtime._log_graph_event(
                safe_graph_id,
                "node_control",
                node_id=safe_node_id,
                node_type_id=type_id or None,
                action="stop",
                state=str(result.get("state") or "idle"),
                cleared_pending=int(result.get("cleared_pending") or 0),
                cleared_inflight=bool(result.get("cleared_inflight")),
                active_cancelled=active_cancelled,
            )
            result["active_cancelled"] = active_cancelled
            return {"ok": True, "state": parse_node_state(result.get("state")), "cancelled": result}
        if type_id != "clock_node":
            raise HTTPException(status_code=400, detail="node control is not supported for this node type")
        if action not in {"start", "stop"}:
            raise HTTPException(status_code=400, detail="action is required")

        result = self._control_clock_node(config_path, cfg, action)
        self.graph_runtime._log_graph_event(
            safe_graph_id,
            "node_control",
            node_id=safe_node_id,
            node_type_id=type_id,
            action=action,
            state=str((result.get("config") or {}).get("state") or ""),
        )
        if action == "start":
            self.graph_runtime._ensure_graph_runner(safe_graph_id)
            self.graph_runtime._wake_graph_runner(safe_graph_id)
            self.graph_runtime._refresh_scheduled_node(safe_graph_id, safe_node_id)
        elif action == "stop":
            self.graph_runtime._unregister_scheduled_node(safe_graph_id, safe_node_id)
        return {"ok": True, "state": result.get("state")}
