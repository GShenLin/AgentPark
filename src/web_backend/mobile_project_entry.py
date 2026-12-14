"""Resolve a project's latest conversation from visible nodes and their saved history."""
from datetime import datetime
from typing import TypedDict

from src.node_storage.node_execution_context import resolve_node_storage_paths
from src.node_storage.node_memory_store import load_recent_node_memory_records
from src.node_storage.node_session_store import DEFAULT_SESSION_ID, SESSION_NODE_TYPES, list_sessions


class ProjectConversation(TypedDict):
    node_id: str
    session_id: str | None


def latest_project_conversation(runtime, graph_id: str, nodes: list[dict], *,
                                owner_access: bool) -> ProjectConversation | None:
    latest: ProjectConversation | None = None
    latest_key: tuple[float, str, str] | None = None
    for node in nodes:
        node_id = node["id"]
        config_path = runtime._node_config_path(node_id, graph_id)
        has_sessions = owner_access and node["type_id"] in SESSION_NODE_TYPES
        sessions = list_sessions(config_path) if has_sessions else [{"id": DEFAULT_SESSION_ID, "archived": False, "created_at": ""}]
        for session in sessions:
            if session["archived"]:
                continue
            session_id = session["id"]
            paths = resolve_node_storage_paths(config_path, session_id)
            records = load_recent_node_memory_records(**paths, limit=1, roles={"user", "assistant"})
            timestamp = records[-1]["created_at"] if records else session["created_at"]
            if not timestamp:
                continue
            key = (datetime.fromisoformat(timestamp).timestamp(), node_id, session_id)
            if latest_key is None or key > latest_key:
                latest_key = key
                latest = {"node_id": node_id, "session_id": session_id if has_sessions else None}
    return latest
