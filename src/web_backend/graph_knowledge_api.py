"""Compare-and-set edits of Graph knowledge, independent of canvas snapshots."""
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict

from src.knowledge.node_access import validate_selection_update
from src.knowledge.selection import KnowledgeIds
from src.workspace_settings import get_workspace_root
from src.node_storage.graph_config_file import read_graph_config, write_graph_config
from src.node_storage.graph_layout_lock import graph_layout_lock


class GraphKnowledgeUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    expected_knowledge_ids: KnowledgeIds
    knowledge_ids: KnowledgeIds


def register_graph_knowledge_routes(app, core):
    router = APIRouter(prefix="/api/graphs/{graph_id}/knowledge", tags=["knowledge"])

    def config_path(graph_id: str, request: Request) -> Path:
        if core.graph_runtime._sanitize_graph_id(graph_id) != graph_id:
            raise HTTPException(400, "invalid graph id")
        core.graph_api.require_graph_visible(graph_id, request)
        path = Path(core.graph_runtime._graph_dir(graph_id)) / "config.json"
        if not path.is_file() and graph_id != "default":
            raise HTTPException(404, "graph not found")
        return path

    def read(path: Path, graph_id: str) -> dict:
        return read_graph_config(str(path)) if path.is_file() else {"id": graph_id, "name": graph_id}

    @router.get("")
    def get_selection(graph_id: str, request: Request):
        return {"knowledge_ids": read(config_path(graph_id, request), graph_id).get("knowledge_ids", [])}

    @router.put("")
    def update_selection(graph_id: str, payload: GraphKnowledgeUpdate, request: Request):
        path = config_path(graph_id, request)
        with graph_layout_lock(str(path.parent)):
            graph = read(path, graph_id)
            if graph.get("knowledge_ids", []) != payload.expected_knowledge_ids:
                raise HTTPException(409, "Graph 知识库已被修改，请刷新后重试")
            try:
                validate_selection_update(Path(get_workspace_root()), payload.knowledge_ids, payload.expected_knowledge_ids)
            except ValueError as exc:
                raise HTTPException(400, str(exc)) from exc
            graph["knowledge_ids"] = payload.knowledge_ids
            write_graph_config(str(path), graph)
        return {"knowledge_ids": payload.knowledge_ids}

    app.include_router(router)
