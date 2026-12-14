"""Remove obsolete Board shortcuts now that device chat owns its conversations."""

from pathlib import Path

from src.node_storage.node_config_service import node_config_service

RETIRED_CHAT_NODE = "device_messager_node"


def remove_retired_chat_nodes(core, graphs_dir: Path) -> None:
    if not graphs_dir.is_dir():
        return
    runtime = core.graph_runtime
    for path in sorted(graphs_dir.glob("*/*/config.json")):
        graph, node = path.parent.parent.name, path.parent.name
        if (node == "agents" or runtime._sanitize_graph_id(graph) != graph
                or runtime._sanitize_node_id(node) != node
                or not runtime._is_safe_subdir(str(graphs_dir), str(path.parent))):
            continue
        cfg = node_config_service.read_persistent_strict(str(path))
        if cfg.get("type_id") == RETIRED_CHAT_NODE:
            core.node_ops.delete_node_instance(node, graph)
