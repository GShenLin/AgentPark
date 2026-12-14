"""Read tray projections from canonical node configuration and commit metadata."""
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, StrictStr

from src.node_storage.graph_config_file import read_graph_config
from src.node_storage.node_config_errors import NodeConfigNotFoundError
from src.node_storage.node_config_service import node_config_service
from src.node_storage.node_conversation_activity import read_conversation_commit
from .node_notes import normalize_node_notes


class TrayNode(BaseModel):
    model_config = ConfigDict(extra="forbid")
    graph_id: StrictStr
    node_id: StrictStr
    name: StrictStr
    note: StrictStr
    state: Literal["idle", "working", "stop"]
    saved_at_ns: int | None


class TraySnapshot(BaseModel):
    model_config = ConfigDict(extra="forbid")
    recent: list[TrayNode]
    working: list[TrayNode]


def build_tray_snapshot(graphs_root: Path) -> TraySnapshot:
    nodes: list[TrayNode] = []
    graph_notes: dict[str, dict[str, str]] = {}
    # Enumerate node configs, never infer activity from arbitrary file mtimes.
    for config_path in sorted(graphs_root.glob("*/*/config.json")):
        if config_path.parent.name == "agents":
            continue
        try:
            persistent = node_config_service.read_persistent_strict(str(config_path))
            config = node_config_service.with_runtime_fields(str(config_path), persistent, {"state"})
        except NodeConfigNotFoundError:
            continue  # A node can be deleted between enumeration and reading.
        graph_dir = config_path.parent.parent
        graph_id = graph_dir.name
        if graph_id not in graph_notes:
            graph_path = graph_dir / "config.json"
            graph = read_graph_config(str(graph_path)) if graph_path.exists() else {}
            graph_notes[graph_id] = normalize_node_notes(graph.get("node_notes"))
        nodes.append(TrayNode(
            graph_id=graph_id,
            node_id=config["node_id"],
            name=config.get("DisplayName") or config["node_id"],
            note=graph_notes[graph_id].get(config["node_id"], ""),
            state=config["state"],
            saved_at_ns=read_conversation_commit(config_path.parent),
        ))
    recent = sorted((node for node in nodes if node.saved_at_ns is not None),
                    key=lambda node: node.saved_at_ns, reverse=True)[:10]
    working = sorted((node for node in nodes if node.state == "working"),
                     key=lambda node: (node.graph_id, node.name, node.node_id))
    return TraySnapshot(recent=recent, working=working)
