"""Session-scoped ACP state inspection and live control mutation endpoints."""
from __future__ import annotations

import json
from pathlib import Path
import threading

from fastapi import HTTPException, Request
from pydantic import BaseModel, ConfigDict

from src.harness.acp_controls import discover_session_state
from src.harness.acp_session_state import load_discovery_cache, load_session_meta, save_discovery_cache
from src.harness.acp_sessions import load_acp_branch_selections
from src.harness.acp_targets import DEFAULT_CONFIG, TARGETS, parse_config
from src.harness.config import load_cli_request
from src.harness.contracts import HarnessContext
from src.harness.process_manager import HarnessProcesses
from src.harness.registry import AGENTPARK_ACP
from src.node_storage.node_session_store import SessionNotFound, read_session, session_directory
from src.node_storage.node_session_turns import inflight_sessions
from src.node_storage.runtime_state_memory_store import runtime_state_memory_store
from .acp_access import require_acp_catalog_access, require_acp_selection_access
from .domain_base import DomainBase
from .request_access import has_owner_access
from .shared import _read_json_dict


class AcpControlChange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    config_id: str
    value: str | bool
    apply_when_idle: bool = False


_QUEUEABLE_MID_TURN_CONTROLS = frozenset(
    {
        "model",
        "mode",
        "fast",
        "fast-mode",
        "service_tier",
        "reasoning_effort",
        "reasoning-effort",
        "thought_level",
        "thinking_budget",
    }
)
_PENDING_CONTROLS_LOCK = threading.Lock()
_PENDING_CONTROLS: dict[str, dict[str, str | bool]] = {}


def _pending_key(sess_dir: str) -> str:
    return str(Path(sess_dir).resolve())


def queue_pending_acp_control(sess_dir: str, config_id: str, value: str | bool) -> dict[str, str | bool]:
    key = _pending_key(sess_dir)
    with _PENDING_CONTROLS_LOCK:
        bucket = _PENDING_CONTROLS.setdefault(key, {})
        bucket[config_id] = value
        return dict(bucket)


def peek_pending_acp_controls(sess_dir: str) -> dict[str, str | bool]:
    key = _pending_key(sess_dir)
    with _PENDING_CONTROLS_LOCK:
        return dict(_PENDING_CONTROLS.get(key) or {})


def drain_pending_acp_controls(sess_dir: str) -> dict[str, str | bool]:
    key = _pending_key(sess_dir)
    with _PENDING_CONTROLS_LOCK:
        return dict(_PENDING_CONTROLS.pop(key, None) or {})


def clear_pending_acp_control(sess_dir: str, config_id: str) -> None:
    key = _pending_key(sess_dir)
    with _PENDING_CONTROLS_LOCK:
        bucket = _PENDING_CONTROLS.get(key)
        if bucket is not None:
            bucket.pop(config_id, None)
            if not bucket:
                _PENDING_CONTROLS.pop(key, None)


def apply_pending_acp_controls_to_adapter(sess_dir: str, adapter: object) -> dict[str, str | bool]:
    """Drain and apply queued ACP controls directly on a live idle adapter, preserving unapplied entries on error."""
    set_control = getattr(adapter, "set_control", None)
    if not callable(set_control):
        return {}
    pending = drain_pending_acp_controls(sess_dir)
    if not pending:
        return {}
    applied: dict[str, str | bool] = {}
    remaining = dict(pending)
    try:
        for cid, val in list(remaining.items()):
            set_control(cid, val)
            applied[cid] = val
            remaining.pop(cid, None)
        return applied
    except Exception:
        if remaining:
            key = _pending_key(sess_dir)
            with _PENDING_CONTROLS_LOCK:
                bucket = _PENDING_CONTROLS.setdefault(key, {})
                for cid, val in remaining.items():
                    bucket.setdefault(cid, val)
        raise


_DISCOVERY_LOCKS_GUARD = threading.Lock()
_DISCOVERY_LOCKS: dict[tuple[str, str, str], threading.Lock] = {}


def _discovery_lock(cache_dir: Path, target_id: str, selections: dict) -> threading.Lock:
    key = (str(cache_dir.resolve()), target_id, json.dumps(selections, sort_keys=True, ensure_ascii=False))
    with _DISCOVERY_LOCKS_GUARD:
        lock = _DISCOVERY_LOCKS.get(key)
        if lock is None:
            lock = _DISCOVERY_LOCKS[key] = threading.Lock()
        return lock


class AcpSessionApiDomain(DomainBase):
    def _resolve_acp_session(
        self,
        node_id: str,
        session_id: str,
        graph_id: str,
        request: Request,
        *,
        require_owner: bool = False,
    ) -> tuple[str, str, str, dict, str]:
        self.core.access_api.require_developer(request)
        if require_owner and not has_owner_access(request):
            raise HTTPException(403, "ACP session controls require owner access.")
        graph = self.graph_runtime._sanitize_graph_id(graph_id)
        self.core.graph_api.require_graph_visible(graph, request)
        node = self.graph_runtime._resolve_existing_node_id(graph, node_id)
        self.core.node_ops.require_node_visible(node, graph, request)
        config_path = self.graph_runtime._node_config_path(node, graph)
        config = _read_json_dict(config_path)
        if config.get("type_id") != "acp_agent_node":
            raise HTTPException(422, "Only ACP nodes support ACP session controls.")
        require_acp_selection_access(config, request)
        if config.get("_delete_requested"):
            raise HTTPException(409, "Node is being deleted.")
        try:
            read_session(config_path, session_id)
        except SessionNotFound as exc:
            raise HTTPException(404, str(exc)) from exc
        sess_dir = str(session_directory(config_path, session_id))
        return graph, node, config_path, config, sess_dir

    def get_acp_session_state(
        self,
        node_id: str,
        session_id: str,
        graph_id: str = "",
        refresh: bool = False,
        request: Request = None,
    ) -> dict:
        graph, node, config_path, config, sess_dir = self._resolve_acp_session(
            node_id, session_id, graph_id, request,
        )
        raw_acp_config = config.get("acp_config")
        target_id, selections = parse_config(raw_acp_config if raw_acp_config is not None else DEFAULT_CONFIG)
        manager = HarnessProcesses.instance()
        adapter = manager.peek_adapter(sess_dir)
        if adapter is not None and getattr(adapter, "session_state", None) is not None:
            state = adapter.session_state
            require_acp_catalog_access(state.target_id, request)
            if state.target_id == target_id and (state.node_selections is None or state.node_selections == selections):
                return {**state.to_dict(), "live": True, "pending_controls": peek_pending_acp_controls(sess_dir)}

        ctx = HarnessContext(
            config_path,
            sess_dir,
            {"graph_id": graph, "node_instance_id": node, "access_role": "developer"},
        )
        req = load_cli_request("acp_agent", ctx, config_override=config)
        meta = load_session_meta(req.state_dir)
        has_valid_meta = (
            bool(meta)
            and (not meta.get("target_id") or meta.get("target_id") == target_id)
            and meta.get("node_selections") == selections
        )
        if has_valid_meta:
            controls_list = list(meta.get("controls") or [])
            commands_list = list(meta.get("commands") or [])
            capabilities = dict(meta.get("capabilities") or {})
            steering_supported = meta.get("steering_supported") is True
            saved_selections = meta.get("selections") if isinstance(meta.get("selections"), dict) else {}
            if target_id == AGENTPARK_ACP.id:
                effective_selections = saved_selections if controls_list else dict(selections)
            else:
                effective_selections = dict(saved_selections)
        else:
            branch_meta = {} if meta else load_acp_branch_selections(req.state_dir)
            if (
                isinstance(branch_meta.get("selections"), dict)
                and branch_meta.get("node_selections") == selections
            ):
                effective_selections = dict(branch_meta["selections"])
            else:
                effective_selections = dict(selections)
            cache_dir = Path(config_path).resolve().parent / ".harness" / "acp_agent" / target_id
            cached = load_discovery_cache(cache_dir, target_id, effective_selections)
            if cached is None and refresh:
                with _discovery_lock(cache_dir, target_id, effective_selections):
                    cached = load_discovery_cache(cache_dir, target_id, effective_selections)
                    if cached is None:
                        try:
                            discovered = discover_session_state({"target": target_id, "selections": effective_selections})
                        except (ValueError, RuntimeError, OSError, TimeoutError) as exc:
                            raise HTTPException(503, str(exc)) from exc
                        cached = save_discovery_cache(cache_dir, target_id, effective_selections, discovered)
            controls_list = list(cached["controls"]) if cached is not None else []
            commands_list = list(cached["commands"]) if cached is not None else []
            capabilities = dict(cached["capabilities"]) if cached is not None else {}
            steering_supported = cached["steering_supported"] is True if cached is not None else False
        return {
            "target_id": target_id,
            "target_label": TARGETS[target_id].label,
            "session_id": str(meta.get("session_id") or "") if meta.get("target_id") in (None, "", target_id) else "",
            "capabilities": capabilities,
            "steering_supported": steering_supported,
            "controls": controls_list,
            "commands": commands_list,
            "session_info": dict(meta.get("session_info") or {}) if has_valid_meta else {},
            "selections": effective_selections,
            "pending_controls": peek_pending_acp_controls(sess_dir),
            "live": False,
        }

    def set_acp_session_control(
        self,
        node_id: str,
        session_id: str,
        payload: AcpControlChange,
        graph_id: str = "",
        request: Request = None,
    ) -> dict:
        graph, node, config_path, _config, sess_dir = self._resolve_acp_session(
            node_id, session_id, graph_id, request, require_owner=True,
        )
        runtime_state = runtime_state_memory_store.snapshot(config_path)
        if session_id in inflight_sessions(runtime_state):
            if payload.apply_when_idle or payload.config_id in _QUEUEABLE_MID_TURN_CONTROLS:
                pending = queue_pending_acp_control(sess_dir, payload.config_id, payload.value)
                adapter = HarnessProcesses.instance().peek_adapter(sess_dir)
                queue_hook = getattr(adapter, "queue_control", None) if adapter is not None else None
                if callable(queue_hook):
                    queue_hook(payload.config_id, payload.value)
                return {
                    "status": "queued_for_next_turn",
                    "queued": True,
                    "config_id": payload.config_id,
                    "value": payload.value,
                    "pending_controls": pending,
                    "live": adapter is not None,
                }
            raise HTTPException(409, "Wait for the current turn to finish before changing ACP controls.")
        ctx = HarnessContext(
            config_path,
            sess_dir,
            {"graph_id": graph, "node_instance_id": node, "access_role": "developer"},
        )
        try:
            clear_pending_acp_control(sess_dir, payload.config_id)
            updated = HarnessProcesses.instance().run_live_control(
                "acp_agent",
                ctx,
                lambda adapter: adapter.set_control(payload.config_id, payload.value),
            )
            return {**updated, "live": True, "pending_controls": peek_pending_acp_controls(sess_dir)}
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        except RuntimeError as exc:
            message = str(exc)
            if (payload.apply_when_idle or payload.config_id in _QUEUEABLE_MID_TURN_CONTROLS) and "busy" in message.lower():
                pending = queue_pending_acp_control(sess_dir, payload.config_id, payload.value)
                return {
                    "status": "queued_for_next_turn",
                    "queued": True,
                    "config_id": payload.config_id,
                    "value": payload.value,
                    "pending_controls": pending,
                    "live": HarnessProcesses.instance().peek_adapter(sess_dir) is not None,
                }
            status = 409 if "busy" in message.lower() or "stopping" in message.lower() else 503
            raise HTTPException(status, message) from exc
        except OSError as exc:
            raise HTTPException(503, str(exc)) from exc

    def flush_pending_acp_controls(
        self,
        node_id: str,
        session_id: str,
        graph_id: str = "",
        request: Request = None,
    ) -> dict | None:
        graph, node, config_path, _config, sess_dir = self._resolve_acp_session(
            node_id, session_id, graph_id, request, require_owner=True,
        )
        pending = drain_pending_acp_controls(sess_dir)
        if not pending:
            return None
        ctx = HarnessContext(
            config_path,
            sess_dir,
            {"graph_id": graph, "node_instance_id": node, "access_role": "developer"},
        )
        updated: dict = {}
        remaining = dict(pending)

        def _apply_all(adapter):
            nonlocal updated
            for cid, val in list(remaining.items()):
                updated = adapter.set_control(cid, val)
                remaining.pop(cid, None)
            return updated

        try:
            result = HarnessProcesses.instance().run_live_control("acp_agent", ctx, _apply_all)
            return {**result, "live": True, "applied_controls": pending, "pending_controls": peek_pending_acp_controls(sess_dir)}
        except Exception:
            if remaining:
                key = _pending_key(sess_dir)
                with _PENDING_CONTROLS_LOCK:
                    bucket = _PENDING_CONTROLS.setdefault(key, {})
                    for cid, val in remaining.items():
                        bucket.setdefault(cid, val)
            raise
