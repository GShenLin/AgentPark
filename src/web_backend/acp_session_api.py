"""Session-scoped ACP state inspection and live control mutation endpoints."""
from __future__ import annotations

from fastapi import HTTPException, Request
from pydantic import BaseModel, ConfigDict

from src.harness.acp_controls import discover
from src.harness.acp_session_state import load_session_meta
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
                return {**state.to_dict(), "live": True}

        ctx = HarnessContext(
            config_path,
            sess_dir,
            {"graph_id": graph, "node_instance_id": node, "access_role": "developer"},
        )
        req = load_cli_request("acp_agent", ctx, config_override=config)
        meta = load_session_meta(req.state_dir)
        controls_list = list(meta.get("controls") or [])
        saved_selections = meta.get("selections") if isinstance(meta.get("selections"), dict) else {}
        if meta.get("node_selections") != selections:
            controls_list = []
            effective_selections = dict(selections)
        elif target_id == AGENTPARK_ACP.id:
            effective_selections = saved_selections if controls_list else dict(selections)
        else:
            effective_selections = dict(saved_selections)
        if refresh and not controls_list:
            try:
                controls_list = discover({"target": target_id, "selections": effective_selections})
            except (ValueError, RuntimeError, OSError, TimeoutError) as exc:
                raise HTTPException(503, str(exc)) from exc
        return {
            "target_id": target_id,
            "target_label": TARGETS[target_id].label,
            "session_id": str(meta.get("session_id") or ""),
            "capabilities": dict(meta.get("capabilities") or {}),
            "steering_supported": meta.get("steering_supported") is True,
            "controls": controls_list,
            "commands": list(meta.get("commands") or []),
            "session_info": dict(meta.get("session_info") or {}),
            "selections": effective_selections,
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
            raise HTTPException(409, "Wait for the current turn to finish before changing ACP controls.")
        ctx = HarnessContext(
            config_path,
            sess_dir,
            {"graph_id": graph, "node_instance_id": node, "access_role": "developer"},
        )
        try:
            updated = HarnessProcesses.instance().run_live_control(
                "acp_agent",
                ctx,
                lambda adapter: adapter.set_control(payload.config_id, payload.value),
            )
            return {**updated, "live": True}
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        except RuntimeError as exc:
            message = str(exc)
            status = 409 if "busy" in message.lower() or "stopping" in message.lower() else 503
            raise HTTPException(status, message) from exc
        except OSError as exc:
            raise HTTPException(503, str(exc)) from exc
