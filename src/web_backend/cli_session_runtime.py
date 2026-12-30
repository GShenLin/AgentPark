from __future__ import annotations

import json
import os
from datetime import datetime
from datetime import timezone
from typing import Any
from fastapi import Request

from src.harness.claude_sdk import ensure_sdk_on_path

if ensure_sdk_on_path():
    from nodes.claude_node.runtime.session_manager import ClaudeSessionManager
else:
    ClaudeSessionManager = None  # Installed on demand with the Claude Code harness.

from nodes.claude_node.runtime.session_projection import project_session_records
from nodes.claude_node.runtime.session_state import SESSION_STATE_FILENAME
from nodes.claude_node.runtime.session_state import read_selected_session_id
from nodes.claude_node.runtime.session_state import session_runtime_key as claude_runtime_key
from nodes.claude_node.runtime.session_state import write_selected_session_id
from nodes.codex_node.runtime.app_server_client import CodexAppServerError
from src.harness.install_manager import resolve_command
from nodes.codex_node.runtime.session_manager import CodexSessionManager
from nodes.codex_node.runtime.thread_projection import project_thread_records
from nodes.codex_node.runtime.thread_state import THREAD_STATE_FILENAME
from nodes.codex_node.runtime.thread_state import read_selected_thread_id
from nodes.codex_node.runtime.thread_state import session_runtime_key as codex_runtime_key
from nodes.codex_node.runtime.thread_state import write_selected_thread_id
from src.workspace_settings import get_workspace_root

from src.node_storage.node_execution_context import resolve_node_storage_paths
from src.node_storage.node_memory_store import replace_node_memory_records
from src.node_storage.node_session_store import DEFAULT_SESSION_ID, live_target, session_directory
from src.node_storage.node_session_turns import inflight_sessions
from src.node_storage.node_state_machine import parse_node_state
from src.node_storage.runtime_state_memory_store import runtime_state_memory_store
from .service_host import HostBoundService
from .acp_access import require_acp_selection_access
from .shared import HTTPException
from .shared import _read_json_dict


def _claude_session_manager():
    if ClaudeSessionManager is not None:
        return ClaudeSessionManager
    if not ensure_sdk_on_path():
        raise RuntimeError(
            "Claude Agent SDK is not installed. Install Claude Code in Settings -> Harness."
        )
    from nodes.claude_node.runtime.session_manager import ClaudeSessionManager as manager
    return manager


class CliSessionRuntime(HostBoundService):
    def list_cli_sessions(self, node_id: str, graph_id: str = "", session_id: str = "",
                          request: Request = None) -> dict[str, Any]:
        target = self._target(node_id, graph_id, session_id=session_id, require_supported=False, request=request)
        if not target["supported"]:
            return self._response(target, active_session_id="", sessions=[])
        try:
            if target["session_kind"] == "acp":
                from src.harness.acp_sessions import list_acp_sessions
                supported, active_session_id, sessions = list_acp_sessions(
                    target["config_path"], target["config"], target["session_dir"],
                )
                if not supported:
                    return self._response({**target, "supported": False}, active_session_id="", sessions=[])
                return self._response(target, active_session_id=active_session_id, sessions=sessions)
            active_session_id = self._read_selected(target)
            sessions = self._list(target)
            if active_session_id and all(item["id"] != active_session_id for item in sessions):
                active = self._active_summary(target, active_session_id)
                sessions.insert(0, active)
        except (CodexAppServerError, OSError, RuntimeError, TimeoutError, TypeError, ValueError) as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        return self._response(
            target,
            active_session_id=active_session_id,
            sessions=sessions,
        )

    def select_cli_session(
        self,
        node_id: str,
        payload: dict,
        graph_id: str = "",
        node_session_id: str = "",
        request: Request = None,
    ) -> dict[str, Any]:
        target = self._target(node_id, graph_id, session_id=node_session_id, require_supported=True, request=request)
        config = _read_json_dict(target["config_path"])
        if target["session_kind"] == "acp":
            state = runtime_state_memory_store.snapshot(target["config_path"])
            is_busy = target["node_session_id"] in inflight_sessions(state)
        else:
            is_busy = parse_node_state(config.get("state")) == "working"
        if is_busy:
            raise HTTPException(
                status_code=409,
                detail=f"Cannot switch {target['session_label']} Session while the node is working.",
            )
        raw_session_id = (payload or {}).get("session_id") if isinstance(payload, dict) else None
        if raw_session_id is None:
            raise HTTPException(
                status_code=400,
                detail="session_id is required; use an empty string for New Session.",
            )
        session_id = str(raw_session_id or "").strip()
        records: list[dict[str, Any]] = []
        selected_cwd = target["cwd"]
        acp_state = None
        if session_id:
            try:
                if target["session_kind"] == "acp":
                    from src.harness.acp_sessions import AcpSessionUnsupportedError, load_acp_session_history
                    records, selected_cwd, acp_state = load_acp_session_history(
                        target["config_path"], target["config"], target["session_dir"], session_id,
                    )
                else:
                    records = self._read_records(target, session_id)
            except HTTPException:
                raise
            except ValueError as exc:
                if target["session_kind"] == "acp" and type(exc).__name__ == "AcpSessionUnsupportedError":
                    raise HTTPException(status_code=422, detail=str(exc)) from exc
                raise HTTPException(status_code=502, detail=str(exc)) from exc
            except (CodexAppServerError, OSError, RuntimeError, TimeoutError, TypeError) as exc:
                raise HTTPException(status_code=502, detail=str(exc)) from exc
        self._close_runtime_session(target)
        try:
            replace_node_memory_records(
                target["memory_path"],
                target["messages_path"],
                records,
            )
            if target["session_kind"] == "acp":
                from src.harness.acp_sessions import write_acp_selected_session
                write_acp_selected_session(
                    target["config_path"], target["config"], target["session_dir"], session_id, selected_cwd, acp_state,
                )
            else:
                self._write_selected(target, session_id)
        except Exception as exc:
            raise HTTPException(
                status_code=500,
                detail=f"Failed to select {target['session_label']} Session: {exc}",
            ) from exc
        if target["session_kind"] == "acp":
            store, live_key = live_target(self.core, target["node_id"], target["node_session_id"])
            store.clear(target["graph_id"], live_key)
        else:
            self.core.node_live_outputs.clear(target["graph_id"], target["node_id"])
        return {
            "ok": True,
            **self.list_cli_sessions(target["node_id"], target["graph_id"], target["node_session_id"], request),
        }

    def _list(self, target: dict[str, Any]) -> list[dict[str, Any]]:
        if target["session_kind"] == "codex":
            threads = CodexSessionManager.instance().list_threads(target["command"])
            return [_codex_summary(thread) for thread in threads]
        sessions = _claude_session_manager().instance().list_sessions(target["cwd"])
        return [_claude_summary(session) for session in sessions]

    def _active_summary(self, target: dict[str, Any], session_id: str) -> dict[str, Any]:
        if target["session_kind"] == "codex":
            thread = CodexSessionManager.instance().read_thread(target["command"], session_id)
            return _codex_summary(thread)
        info = _claude_session_manager().instance().get_session_info(target["cwd"], session_id)
        return _claude_summary(info) if info is not None else _missing_summary(session_id)

    def _read_records(self, target: dict[str, Any], session_id: str) -> list[dict[str, Any]]:
        if target["session_kind"] == "codex":
            thread = CodexSessionManager.instance().read_thread(target["command"], session_id)
            return project_thread_records(thread)
        messages = _claude_session_manager().instance().read_session(target["cwd"], session_id)
        return project_session_records(messages)

    def _read_selected(self, target: dict[str, Any]) -> str:
        if target["session_kind"] == "codex":
            return read_selected_thread_id(target["state_path"])
        return read_selected_session_id(target["state_path"])

    def _write_selected(self, target: dict[str, Any], session_id: str) -> None:
        if target["session_kind"] == "codex":
            write_selected_thread_id(target["state_path"], session_id)
        else:
            write_selected_session_id(target["state_path"], session_id)

    def _close_runtime_session(self, target: dict[str, Any]) -> None:
        from src.harness.process_manager import HarnessProcesses
        if HarnessProcesses._instance is not None:
            HarnessProcesses._instance.forget(target["session_dir"])
        if target["session_kind"] == "acp":
            return
        if target["session_kind"] == "codex":
            runtime_key = codex_runtime_key(
                target["graph_id"],
                target["node_id"],
                target["state_path"],
            )
            CodexSessionManager.instance().close_session(runtime_key)
        else:
            runtime_key = claude_runtime_key(
                target["graph_id"],
                target["node_id"],
                target["state_path"],
            )
            _claude_session_manager().instance().close_session(runtime_key)

    def _response(
        self,
        target: dict[str, Any],
        *,
        active_session_id: str,
        sessions: list[dict[str, Any]],
    ) -> dict[str, Any]:
        return {
            "supported": target["supported"],
            "session_kind": target["session_kind"],
            "session_label": target["session_label"],
            "node_id": target["node_id"],
            "graph_id": target["graph_id"],
            "active_session_id": active_session_id,
            "is_new_session": not bool(active_session_id),
            "sessions": sessions,
        }

    def _target(
        self,
        node_id: str,
        graph_id: str,
        *,
        session_id: str = "",
        require_supported: bool,
        request: Request | None,
    ) -> dict[str, Any]:
        safe_graph_id = self.graph_runtime._sanitize_graph_id(graph_id)
        safe_node_id = self.graph_runtime._resolve_existing_node_id(safe_graph_id, node_id)
        config_path = self.graph_runtime._node_config_path(safe_node_id, safe_graph_id)
        config = _read_json_dict(config_path)
        type_id = str(config.get("type_id") or "").strip()
        if type_id == "acp_agent_node":
            require_acp_selection_access(config, request)
        session_kind = {"codex_node": "codex", "claude_node": "claude", "acp_agent_node": "acp"}.get(type_id, "")
        supported = bool(session_kind)
        if require_supported and not supported:
            raise HTTPException(
                status_code=400,
                detail=f"Node {safe_node_id!r} does not support native CLI Sessions.",
            )
        node_directory = os.path.dirname(config_path)
        node_session_id = str(session_id or "").strip() or DEFAULT_SESSION_ID
        session_dir = session_directory(config_path, node_session_id)
        session_label = {"codex": "Codex", "claude": "Claude"}.get(session_kind, "")
        if session_kind == "acp":
            from src.harness.acp_sessions import resolve_acp_working_directory
            from src.harness.acp_targets import DEFAULT_CONFIG, TARGETS, parse_config
            raw_acp_config = config.get("acp_config")
            acp_value = raw_acp_config if raw_acp_config is not None else DEFAULT_CONFIG
            if not require_supported and isinstance(acp_value, dict) and acp_value.get("target") == "":
                supported = False
                cwd = os.path.abspath(get_workspace_root())
                storage_paths = resolve_node_storage_paths(config_path, node_session_id)
                memory_path = storage_paths["memory_path"]
                messages_path = storage_paths["messages_path"]
            else:
                target_id, _ = parse_config(acp_value)
                session_label = TARGETS[target_id].label
                cwd = resolve_acp_working_directory(config_path, config)
                storage_paths = resolve_node_storage_paths(config_path, node_session_id)
                memory_path = storage_paths["memory_path"]
                messages_path = storage_paths["messages_path"]
        else:
            cwd = (
                _working_directory(config)
                if session_kind == "claude"
                else os.path.abspath(get_workspace_root())
            )
            memory_path = self.graph_runtime._node_memory_path(safe_node_id, safe_graph_id)
            messages_path = self.graph_runtime._node_messages_path(safe_node_id, safe_graph_id)
        return {
            "supported": supported,
            "session_kind": session_kind,
            "session_label": session_label,
            "node_id": safe_node_id,
            "graph_id": safe_graph_id,
            "node_session_id": node_session_id,
            "config_path": config_path,
            "config": config,
            "session_dir": session_dir,
            "state_path": os.path.join(
                node_directory,
                THREAD_STATE_FILENAME if session_kind == "codex" else SESSION_STATE_FILENAME,
            ),
            "memory_path": memory_path,
            "messages_path": messages_path,
            "command": (
                resolve_command("codex", str(config.get("codex_command") or "codex").strip())
                if session_kind == "codex"
                else ""
            ),
            "cwd": cwd,
        }


def _codex_summary(thread: object) -> dict[str, Any]:
    if not isinstance(thread, dict):
        raise ValueError("Codex thread/list entry must be an object.")
    thread_id = str(thread.get("id") or "").strip()
    if not thread_id:
        raise ValueError("Codex thread/list entry has no id.")
    preview = " ".join(str(thread.get("preview") or "").split())
    name = " ".join(str(thread.get("name") or "").split())
    source = thread.get("source")
    source_text = source if isinstance(source, str) else json.dumps(
        source,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return {
        "id": thread_id,
        "title": name or preview or thread_id,
        "preview": preview,
        "created_at": _timestamp(thread.get("createdAt"), milliseconds=False),
        "updated_at": _timestamp(thread.get("updatedAt"), milliseconds=False),
        "cwd": str(thread.get("cwd") or ""),
        "source": source_text,
        "model_provider": str(thread.get("modelProvider") or ""),
    }


def _claude_summary(session: object) -> dict[str, Any]:
    session_id = str(getattr(session, "session_id", "") or "").strip()
    if not session_id:
        raise ValueError("Claude session entry has no session_id.")
    summary = " ".join(str(getattr(session, "summary", "") or "").split())
    title = " ".join(str(getattr(session, "custom_title", "") or "").split())
    preview = " ".join(str(getattr(session, "first_prompt", "") or summary).split())
    return {
        "id": session_id,
        "title": title or summary or preview or session_id,
        "preview": preview,
        "created_at": _timestamp(getattr(session, "created_at", None), milliseconds=True),
        "updated_at": _timestamp(getattr(session, "last_modified", None), milliseconds=True),
        "cwd": str(getattr(session, "cwd", "") or ""),
        "source": "claude-code",
        "model_provider": "",
    }


def _missing_summary(session_id: str) -> dict[str, Any]:
    return {
        "id": session_id,
        "title": session_id,
        "preview": "",
        "created_at": "",
        "updated_at": "",
        "cwd": "",
        "source": "claude-code",
        "model_provider": "",
    }


def _working_directory(config: dict[str, Any]) -> str:
    raw = str(config.get("working_path") or "").strip()
    cwd = os.path.abspath(os.path.expanduser(raw)) if raw else os.path.abspath(get_workspace_root())
    if not os.path.isdir(cwd):
        raise ValueError(f"CLI Session working_path does not exist: {cwd}")
    return cwd


def _timestamp(value: object, *, milliseconds: bool) -> str:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return ""
    seconds = float(value) / 1000.0 if milliseconds else float(value)
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat().replace("+00:00", "Z")


__all__ = ["CliSessionRuntime"]
