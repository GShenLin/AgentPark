"""REST endpoints for append-only tree JSONL session branching, context edits, and labels."""
from __future__ import annotations

from fastapi import Body, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from src.node_storage.node_execution_context import resolve_node_storage_paths
from src.node_storage.node_memory_records import write_jsonl_records, write_markdown_records
from src.node_storage.node_session_store import (
    SessionArchived,
    SessionNotFound,
    create_session,
    read_session,
    session_directory,
)
from src.node_storage.session_tree import (
    extract_branch_records,
    load_session_tree,
    record_context_edit,
    set_node_label,
    switch_branch,
)
from .node_sessions_api import _session_view
from .service_host import HostBoundService


class SessionBranchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    target_id: str | None = None
    summary: str | None = Field(default=None, max_length=20000)
    read_files: list[str] = Field(default_factory=list, max_length=200)
    modified_files: list[str] = Field(default_factory=list, max_length=200)
    fork: bool = False
    title: str | None = Field(default=None, max_length=120)


class SessionContextEditRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    target_id: str = Field(min_length=1)
    replacement: str | None = Field(default=None, max_length=200000)


class SessionLabelRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    target_id: str = Field(min_length=1)
    label: str | None = Field(default=None, max_length=120)


class NodeSessionTreeApi(HostBoundService):
    def _resolve_session_paths(self, node_id: str, session_id: str, graph_id: str, request: Request, *, viewing: bool):
        graph, node, config_path = self.core.node_ops._session_context(node_id, graph_id, request, viewing=viewing)
        try:
            read_session(config_path, session_id, active=not viewing)
        except SessionNotFound as exc:
            raise HTTPException(404, str(exc)) from exc
        except SessionArchived as exc:
            raise HTTPException(409, str(exc)) from exc
        paths = resolve_node_storage_paths(config_path, session_id=session_id)
        return graph, node, config_path, paths["memory_path"], paths["messages_path"]

    def get_node_session_tree(self, node_id: str, session_id: str, graph_id: str = "", request: Request = None):
        _, _, _, memory_path, messages_path = self._resolve_session_paths(
            node_id, session_id, graph_id, request, viewing=True
        )
        snap = load_session_tree(memory_path, messages_path)
        return {"ok": True, "session_id": session_id, "tree": snap.to_view()}

    def branch_node_session(
        self,
        node_id: str,
        session_id: str,
        body: SessionBranchRequest = Body(...),
        graph_id: str = "",
        request: Request = None,
    ):
        graph, node, config_path, memory_path, messages_path = self._resolve_session_paths(
            node_id, session_id, graph_id, request, viewing=False
        )
        if body.fork:
            try:
                records = extract_branch_records(memory_path, messages_path, leaf_id=body.target_id)
            except KeyError as exc:
                raise HTTPException(404, str(exc)) from exc
            new_doc = create_session(config_path, body.title.strip() if body.title and body.title.strip() else None)
            new_paths = resolve_node_storage_paths(config_path, session_id=new_doc["id"])
            session_directory(config_path, new_doc["id"]).mkdir(parents=True, exist_ok=True)
            write_jsonl_records(new_paths["messages_path"], records)
            write_markdown_records(new_paths["memory_path"], records)
            self.core.node_ops._sessions_changed(graph, node, config_path)
            return {
                "ok": True,
                "forked": True,
                "session": _session_view(new_doc, False),
                "record_count": len(records),
            }

        try:
            snap = switch_branch(
                memory_path,
                messages_path,
                body.target_id,
                summary=body.summary,
                read_files=body.read_files,
                modified_files=body.modified_files,
            )
        except KeyError as exc:
            raise HTTPException(404, str(exc)) from exc
        self.core.node_ops._sessions_changed(graph, node, config_path)
        return {"ok": True, "forked": False, "session_id": session_id, "tree": snap.to_view()}

    def edit_node_session_context(
        self,
        node_id: str,
        session_id: str,
        body: SessionContextEditRequest = Body(...),
        graph_id: str = "",
        request: Request = None,
    ):
        graph, node, config_path, memory_path, messages_path = self._resolve_session_paths(
            node_id, session_id, graph_id, request, viewing=False
        )
        try:
            snap = record_context_edit(memory_path, messages_path, body.target_id, body.replacement)
        except KeyError as exc:
            raise HTTPException(404, str(exc)) from exc
        self.core.node_ops._sessions_changed(graph, node, config_path)
        return {"ok": True, "session_id": session_id, "tree": snap.to_view()}

    def label_node_session_entry(
        self,
        node_id: str,
        session_id: str,
        body: SessionLabelRequest = Body(...),
        graph_id: str = "",
        request: Request = None,
    ):
        graph, node, config_path, memory_path, messages_path = self._resolve_session_paths(
            node_id, session_id, graph_id, request, viewing=False
        )
        try:
            snap = set_node_label(memory_path, messages_path, body.target_id, body.label)
        except KeyError as exc:
            raise HTTPException(404, str(exc)) from exc
        self.core.node_ops._sessions_changed(graph, node, config_path)
        return {"ok": True, "session_id": session_id, "tree": snap.to_view()}


__all__ = ["NodeSessionTreeApi"]
