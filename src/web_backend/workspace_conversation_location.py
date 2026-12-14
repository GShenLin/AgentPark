from __future__ import annotations

from pathlib import Path
from typing import Annotated

from fastapi import HTTPException, Request
from pydantic import BaseModel, ConfigDict, StringConstraints

from src.file_transaction import atomic_write_text
from src.workspace_settings import get_workspace_cache_dir

from .request_access import has_owner_access


LocationId = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=256)]


class WorkspaceConversationLocation(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    graph_id: LocationId
    node_id: LocationId
    session_id: LocationId | None = None


def _location_path() -> Path:
    return Path(get_workspace_cache_dir()) / "desktop_conversation.json"


def read_desktop_conversation(core, request: Request, graphs: list[dict]) -> WorkspaceConversationLocation | None:
    if not has_owner_access(request):
        return None
    try:
        location = WorkspaceConversationLocation.model_validate_json(_location_path().read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    if not any(graph["id"] == location.graph_id for graph in graphs):
        return None
    try:
        core.node_ops.require_node_visible(location.node_id, location.graph_id, request)
        if location.session_id is not None:
            sessions = core.node_ops.list_node_sessions(location.node_id, location.graph_id, request)
            if not any(session["id"] == location.session_id for session in sessions["sessions"]):
                return location.model_copy(update={"session_id": None})
    except HTTPException as exc:
        if exc.status_code == 404:
            return None
        raise
    return location


def save_desktop_conversation(core, location: WorkspaceConversationLocation, request: Request) -> dict:
    if not has_owner_access(request):
        raise HTTPException(403, "Administrator permission is required.")
    core.node_ops.require_node_visible(location.node_id, location.graph_id, request)
    if location.session_id is not None:
        sessions = core.node_ops.list_node_sessions(location.node_id, location.graph_id, request)
        if not any(session["id"] == location.session_id for session in sessions["sessions"]):
            raise HTTPException(404, "Session not found.")
    atomic_write_text(str(_location_path()), location.model_dump_json() + "\n")
    return {"ok": True}
