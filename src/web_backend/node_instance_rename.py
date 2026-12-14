"""Change a node display name without changing its storage identity."""
import os

from src.node_storage.node_config_errors import NodeConfigReadError, NodeConfigWriteError
from src.node_storage.node_config_service import node_config_service
from src.node_identity import validate_display_name
from .service_host import HostBoundService
from .shared import HTTPException


class NodeInstanceRename(HostBoundService):
    def rename_node_instance(self, node_id: str, payload: dict, graph_id: str = ""):
        if not isinstance(payload, dict) or set(payload) != {"DisplayName"}:
            raise HTTPException(status_code=400, detail="rename payload must contain only DisplayName")
        try:
            display_name = validate_display_name(payload["DisplayName"])
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        safe_graph_id = self.graph_runtime._sanitize_graph_id(graph_id)
        safe_node_id = self.graph_runtime._resolve_existing_node_id(safe_graph_id, node_id)
        config_path = self.graph_runtime._node_config_path(safe_node_id, safe_graph_id)
        if not config_path or not os.path.isfile(config_path):
            raise HTTPException(status_code=404, detail="node instance not found")
        try:
            config = node_config_service.patch_persistent_fields(config_path, {"DisplayName": display_name})
        except (NodeConfigReadError, NodeConfigWriteError) as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc

        self.graph_runtime._log_graph_event(
            safe_graph_id, "node_renamed", node_id=safe_node_id,
            DisplayName=display_name, node_type_id=config.get("type_id"),
        )
        return {"ok": True, "node_id": safe_node_id, "DisplayName": display_name,
                "graph_id": safe_graph_id, "type_id": config.get("type_id"), "config_path": config_path}
