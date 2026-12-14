"""Authorized, node-scoped file discovery for chat composers on either device."""
from pathlib import Path
from types import SimpleNamespace
import uuid

from fastapi import HTTPException, Query, Request

from src.runtime_context.agent_environment_context import resolve_agent_configured_working_path, resolve_agent_working_directory
from src.remote_workspace.routing import remote_workspace_target
from src.workspace_file_index import workspace_file_indexes
from src.workspace_file_search import FileSearchQuery, FileSearchResult

from src.node_storage.node_session_store import SessionArchived, SessionNotFound, read_session, resolve_implicit_session, session_directory
from .request_access import has_owner_access
from .service_host import HostBoundService
from .shared import _read_json_dict


class NodeFileMentions(HostBoundService):
    def list_node_file_choices(self, node_id: str, graph_id: str = "", session_id: str = "",
                               query: str = Query(default="", max_length=256), request: Request = None):
        self.core.access_api.require_developer(request)
        graph = self.graph_runtime._sanitize_graph_id(graph_id)
        self.core.graph_api.require_graph_visible(graph, request)
        node = self.graph_runtime._resolve_existing_node_id(graph, node_id)
        self.core.node_ops.require_node_visible(node, graph, request)
        path = self.graph_runtime._node_config_path(node, graph)
        if not path or not Path(path).is_file():
            raise HTTPException(404, "node instance not found")
        config = _read_json_dict(path)
        if config.get("type_id") not in {"agent_node", "codex_node", "claude_node", "acp_agent_node"}:
            raise HTTPException(422, "This node does not support workspace file mentions.")
        if session_id:
            if not has_owner_access(request):
                raise HTTPException(403, "node sessions require owner access")
            try:
                read_session(path, session_id, active=True)
            except SessionNotFound as exc:
                raise HTTPException(404, str(exc)) from exc
            except SessionArchived as exc:
                raise HTTPException(409, str(exc)) from exc
        selected_session = session_id or resolve_implicit_session(path)["id"]
        agent = SimpleNamespace(config={**config, "graph_id": graph,
                                        "node_directory": str(session_directory(path, selected_session))})
        search = FileSearchQuery(query=query)
        try:
            agent.config["working_path"] = resolve_agent_configured_working_path(agent)
            target = remote_workspace_target(agent, "read_file")
            if target is not None:
                remote = self.core.remote_workspace_api
                worker = remote._wait_online(target.worker_id, 1)
                if "search_workspace_files" not in worker["capabilities"]:
                    raise ValueError("目标设备尚不支持文件标记检索，请更新该设备的 AgentPark 或 Remote。")
                result = remote._execute({
                    "task_id": uuid.uuid4().hex, "worker_id": target.worker_id,
                    "tool_name": "search_workspace_files", "working_path": target.working_path,
                    "arguments": search.model_dump(), "timeout_seconds": 5,
                })
                return FileSearchResult.model_validate_json(result).model_dump()
            if config["type_id"] == "acp_agent_node":
                from src.harness.acp_sessions import resolve_acp_working_directory
                root = resolve_acp_working_directory(path, config)
            elif config["type_id"] != "agent_node":
                from .cli_session_runtime import _working_directory
                root = _working_directory(config)
            else:
                root = resolve_agent_working_directory(agent)
            return workspace_file_indexes.search(Path(root), search).model_dump()
        except PermissionError as exc:
            raise HTTPException(403, str(exc)) from exc
        except (LookupError, ConnectionError, RuntimeError, TimeoutError) as exc:
            raise HTTPException(409, str(exc)) from exc
        except (OSError, ValueError) as exc:
            raise HTTPException(422, str(exc)) from exc
