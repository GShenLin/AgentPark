from pathlib import Path

from src.knowledge.ownership import FILENAME, owned_id

from src.node_storage.graph_config_file import read_graph_config
from src.node_storage.node_config_errors import NodeConfigNotFoundError
from src.node_storage.node_config_service import node_config_service
from .node_notes import normalize_node_notes


def knowledge_node_notes(graphs_root: Path) -> dict[str, str]:
    """Project live node notes into settings using library IDs, not display names."""
    result: dict[str, str] = {}
    for graph_path in graphs_root.glob('*/config.json'):
        notes = normalize_node_notes(read_graph_config(str(graph_path)).get('node_notes'))
        if not notes:
            continue
        for marker in graph_path.parent.glob(f'*/{FILENAME}'):
            directory = marker.parent
            try:
                node = node_config_service.read_persistent_strict(str(directory / 'config.json'))
            except NodeConfigNotFoundError:
                continue
            note = notes.get(node.get('node_id') or directory.name)
            if note and (library_id := owned_id(directory)):
                result[library_id] = note
    return result
