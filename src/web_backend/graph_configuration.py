"""Graph configuration reads and writes, separate from listing and lifecycle."""
from __future__ import annotations

import os
from datetime import datetime
from pathlib import Path
from typing import Annotated

from fastapi import Request
from pydantic import BaseModel, ConfigDict, StringConstraints

from src.knowledge.ownership import ensure_graph
from src.knowledge.selection import knowledge_ids
from src.windows_explorer import open_folder_in_foreground
from src.node_storage import runtime_paths
from src.node_storage.graph_config_file import graph_config_version, read_graph_config, write_graph_config
from src.node_storage.graph_grid_layout import normalize_graph_layout, workspace_graph_layout, graph_layout_lock
from .graph_runtime_registry import GraphConfigReadError
from .graph_output_routes import normalize_output_routes
from .node_notes import NodeNotesDataError, normalize_node_notes
from .request_access import has_owner_access, is_local_desktop_request
from .service_host import HostBoundService
from .shared import HTTPException


class RenameGraph(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=240)]


class GraphConfiguration(HostBoundService):
    def rename_graph(self, graph_id: str, payload: RenameGraph, request: Request):
        if not has_owner_access(request):
            raise HTTPException(403, "project renaming requires owner access")
        safe_id = self.graph_runtime._sanitize_graph_id(graph_id)
        if safe_id != graph_id:
            raise HTTPException(400, "invalid project id")
        directory = self.graph_runtime._graph_dir(safe_id)
        config_path = os.path.join(directory, "config.json")
        with graph_layout_lock(directory):
            if os.path.isfile(config_path):
                graph = read_graph_config(config_path)
            elif safe_id == self.default_graph_id:
                graph = {"id": safe_id, "working_path": "", "output_routes": {}}
                os.makedirs(directory, exist_ok=True)
            else:
                raise HTTPException(404, "project not found")
            graph["name"] = payload.name
            write_graph_config(config_path, graph)
        return {"id": safe_id, "name": payload.name}

    def open_graph_folder(self, graph_id: str, request: Request):
        if not is_local_desktop_request(request):
            raise HTTPException(403, "opening a project folder requires the local AgentPark WebUI")
        safe_id = self.graph_runtime._sanitize_graph_id(graph_id)
        if safe_id != graph_id:
            raise HTTPException(400, "invalid project id")
        self.require_graph_visible(safe_id, request)
        directory = self.graph_runtime._graph_dir(safe_id)
        config_path = os.path.join(directory, "config.json")
        graph = read_graph_config(config_path) if os.path.isfile(config_path) else {}
        configured = str(graph.get("working_path") or "").strip()
        path = os.path.abspath(os.path.expanduser(configured)) if configured else directory
        if not os.path.isdir(path):
            raise HTTPException(404, f"project folder does not exist: {path}")
        if os.name != "nt":
            raise HTTPException(501, "opening project folders is only supported on Windows")
        try:
            open_folder_in_foreground(path)
        except Exception as exc:
            raise HTTPException(500, f"failed to open project folder: {exc}") from exc
        return {"ok": True}

    def _sanitize_graph_payload_for_storage(self, payload: dict) -> dict:
        if not isinstance(payload, dict):
            return {}
        graph = dict(payload)
        if "knowledge_ids" in graph:
            try:
                graph["knowledge_ids"] = list(knowledge_ids(graph["knowledge_ids"]))
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
        valid_node_ids = self._graph_node_ids_for_route_validation(graph)
        try:
            graph["output_routes"] = normalize_output_routes(graph.get("output_routes"), valid_node_ids=valid_node_ids)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        graph["working_path"] = str(graph.get("working_path") or "").strip()
        try:
            normalize_graph_layout(graph.get("layout"))
            graph["layout"] = workspace_graph_layout()
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        if "private" in graph and not isinstance(graph.get("private"), bool):
            raise HTTPException(status_code=400, detail="graph private must be a boolean")
        if "node_notes" in graph:
            try:
                graph["node_notes"] = normalize_node_notes(graph.get("node_notes"))
            except NodeNotesDataError as exc:
                raise HTTPException(status_code=400, detail=str(exc))
        graph.pop("nodes", None)
        graph.pop("links", None)
        return graph

    def _graph_node_ids_for_route_validation(self, graph: dict) -> set[str] | None:
        node_ids: set[str] = set()
        nodes = graph.get("nodes")
        if isinstance(nodes, list):
            for item in nodes:
                if isinstance(item, dict):
                    node_id = str(item.get("id") or "").strip()
                    if node_id:
                        node_ids.add(node_id)
        graph_id = self.graph_runtime._sanitize_graph_id(graph.get("id") or self.default_graph_id)
        graph_dir = self.graph_runtime._graph_dir(graph_id)
        if graph_dir and os.path.isdir(graph_dir):
            for entry in os.listdir(graph_dir):
                if entry == "agents":
                    continue
                config_path = os.path.join(graph_dir, entry, "config.json")
                if os.path.exists(config_path):
                    node_ids.add(entry)
        return node_ids or None

    def get_graph(self, graph_id: str, if_version: int = 0, request: Request = None):
        safe_id = self.graph_runtime._sanitize_graph_id(graph_id)
        if not safe_id:
            raise HTTPException(status_code=400, detail="invalid graph id")
        self.require_graph_visible(safe_id, request)
        self.graph_runtime._log_graph_event(safe_id, "graph_load_api")
        graphs_dir = runtime_paths._get_graphs_dir()
        config_path = os.path.join(graphs_dir, safe_id, "config.json")
        if not os.path.exists(config_path):
            if safe_id == "default":
                return {"graph": {"id": "default", "name": "default", "output_routes": {}, "version": 0}}
            raise HTTPException(status_code=404, detail="graph not found")
        with graph_layout_lock(os.path.dirname(config_path)):
            try:
                version = graph_config_version(config_path)
                try:
                    requested_version = int(if_version or 0)
                except Exception:
                    requested_version = 0
                if requested_version > 0 and version <= requested_version:
                    return {"graph": {"id": safe_id, "version": version, "unchanged": True}}
                payload = read_graph_config(config_path)
                cleaned = self._sanitize_graph_payload_for_storage(payload)
                if cleaned != payload:
                    write_graph_config(config_path, cleaned)
                    version = graph_config_version(config_path)
                cleaned["output_routes"] = self.filter_output_routes_for_request(
                    safe_id,
                    cleaned.get("output_routes"),
                    request,
                )
                cleaned["version"] = version
                return {"graph": cleaned}
            except Exception as exc:
                raise HTTPException(status_code=500, detail=str(exc))

    def save_graph(self, graph_id: str, payload: dict, request: Request = None):
        graph = (payload or {}).get("graph")
        safe_id = self.graph_runtime._sanitize_graph_id(graph_id)
        if not safe_id:
            raise HTTPException(status_code=400, detail="invalid graph id")
        if not isinstance(graph, dict):
            raise HTTPException(status_code=400, detail="graph is required")
        if "knowledge_ids" in graph:
            try:
                knowledge_ids(graph["knowledge_ids"])
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
        self.require_graph_visible(safe_id, request)

        save_reason = str((payload or {}).get("save_reason") or "").strip()
        raw_source_graph_id = graph.get("source_graph_id")
        if raw_source_graph_id is None:
            raw_source_graph_id = (payload or {}).get("source_graph_id")
        source_graph_id = ""
        if str(raw_source_graph_id or "").strip():
            source_graph_id = self.graph_runtime._sanitize_graph_id(raw_source_graph_id)
        self.graph_runtime._log_graph_event(
            safe_id,
            "graph_save_api",
            source_graph_id=source_graph_id,
            save_reason=save_reason,
            nodes_count=len(graph.get("nodes") or []) if isinstance(graph.get("nodes"), list) else None,
            output_routes_count=len(graph.get("output_routes") or {}) if isinstance(graph.get("output_routes"), dict) else None,
        )

        graphs_dir = runtime_paths._get_graphs_dir()
        os.makedirs(graphs_dir, exist_ok=True)
        graph_dir = os.path.join(graphs_dir, safe_id)
        os.makedirs(graph_dir, exist_ok=True)
        config_path = os.path.join(graph_dir, "config.json")
        with graph_layout_lock(graph_dir):
            existing_private = self._graph_is_private(safe_id)
            existing_graph: dict = {}
            if os.path.isfile(config_path):
                try:
                    existing_graph = read_graph_config(config_path)
                except GraphConfigReadError as exc:
                    raise HTTPException(status_code=500, detail=str(exc)) from exc
            graph = dict(graph)
            # Existing graph selections are edited through their compare-and-set endpoint.
            # Canvas snapshots may predate that edit, so they must never revoke it.
            if existing_graph:
                graph["knowledge_ids"] = existing_graph.get("knowledge_ids", [])
            elif source_graph_id:
                source_path = os.path.join(graphs_dir, source_graph_id, "config.json")
                # The default graph may contain nodes before its first canvas save.
                if os.path.isfile(source_path):
                    graph["knowledge_ids"] = read_graph_config(source_path).get("knowledge_ids", [])
            graph.pop("source_graph_id", None)
            graph.pop("private", None)
            graph["output_routes"] = self.merge_remote_output_routes(
                safe_id,
                graph.get("output_routes"),
                existing_graph.get("output_routes"),
                request,
            )
            graph = self._sanitize_graph_payload_for_storage(graph)
            graph["id"] = safe_id
            if existing_private:
                graph["private"] = True
            if not graph.get("name"):
                graph["name"] = existing_graph.get("name") or safe_id
            if source_graph_id and source_graph_id != safe_id:
                self._copy_graph_artifacts(source_graph_id, graph_dir, safe_id)
            try:
                write_graph_config(config_path, graph)
                ensure_graph(Path(runtime_paths._get_runtime_root()), Path(graph_dir))
                if source_graph_id and source_graph_id != safe_id:
                    self.graph_runtime._register_all_scheduled_nodes(force_rebuild=True)
                updated_at = datetime.fromtimestamp(os.path.getmtime(config_path)).strftime("%Y-%m-%d %H:%M:%S")
                return {"graph": {"id": safe_id, "name": graph.get("name"), "updated_at": updated_at}}
            except Exception as exc:
                raise HTTPException(status_code=500, detail=str(exc))
