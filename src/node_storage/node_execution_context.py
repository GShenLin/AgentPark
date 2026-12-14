import os

from .node_memory_paths import MEMORY_FILENAME, MESSAGES_FILENAME
from .node_session_store import DEFAULT_SESSION_ID, session_directory


NODE_CONFIG_PATH_CONTEXT_KEY = "node_config_path"


def bind_node_storage_context(context: dict, config_path: str, session_id: str = DEFAULT_SESSION_ID) -> dict:
    """Bind one node execution to the storage location selected by the graph runtime."""
    if not isinstance(context, dict):
        raise TypeError("node execution context must be a dictionary")
    raw_config_path = str(config_path or "").strip()
    if not raw_config_path:
        raise ValueError("node config path is required")

    resolved_config_path = os.path.abspath(raw_config_path)
    paths = resolve_node_storage_paths(resolved_config_path, session_id)
    context[NODE_CONFIG_PATH_CONTEXT_KEY] = resolved_config_path
    context["memory_path"] = paths["memory_path"]
    context["messages_path"] = paths["messages_path"]
    context["session_id"] = session_id
    return context


def resolve_node_storage_paths(config_path: str, session_id: str = DEFAULT_SESSION_ID) -> dict[str, str]:
    node_directory = session_directory(config_path, session_id)
    return {
        "memory_path": os.path.join(node_directory, MEMORY_FILENAME),
        "messages_path": os.path.join(node_directory, MESSAGES_FILENAME),
    }
