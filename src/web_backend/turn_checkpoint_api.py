"""Authorized HTTP API handlers for node turn-level file checkpoints."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict

from src.node_storage.node_session_turns import inflight_sessions
from src.workspace_git.shadow_snapshot import ShadowSnapshotError
from src.workspace_git.turn_checkpoint import CheckpointNotFoundError, TurnFileCheckpointService

from .domain_base import DomainBase
from .request_access import has_owner_access
from .shared import _read_json_dict


class CheckpointRestoreBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    paths: list[str] | None = None


class TurnCheckpointApi(DomainBase):
    """Node-scoped turn file checkpoint listing, preview, and conflict-aware restore API."""

    def _resolve_node_checkpoint_context(
        self,
        node_id: str,
        graph_id: str,
        request: Request | None,
        *,
        require_owner: bool = False,
    ) -> tuple[str, str, dict[str, Any], TurnFileCheckpointService]:
        if request is not None:
            self.core.access_api.require_developer(request)
            if require_owner and not has_owner_access(request):
                raise HTTPException(403, "Restoring turn checkpoints requires owner access.")
        graph = self.graph_runtime._sanitize_graph_id(graph_id)
        if request is not None:
            self.core.graph_api.require_graph_visible(graph, request)
        node = self.graph_runtime._resolve_existing_node_id(graph, node_id)
        if request is not None:
            self.core.node_ops.require_node_visible(node, graph, request)
        config_path = self.graph_runtime._node_config_path(node, graph)
        if not config_path or not Path(config_path).is_file():
            raise HTTPException(404, "node instance not found")
        config = _read_json_dict(config_path)
        if config.get("_delete_requested"):
            raise HTTPException(409, "node is being deleted")
        return graph, node, config, TurnFileCheckpointService(Path(config_path).parent)

    def list_checkpoints(
        self,
        node_id: str,
        graph_id: str = "",
        session_id: str = "",
        trace_id: str = "",
        limit: int = 50,
        request: Request = None,
    ) -> dict[str, Any]:
        graph, node, _, service = self._resolve_node_checkpoint_context(node_id, graph_id, request)
        safe_limit = max(1, min(int(limit), 200))
        records = service.list_checkpoints(
            session_id=session_id.strip() or None,
            trace_id=trace_id.strip() or None,
            limit=safe_limit,
        )
        return {
            "graph_id": graph,
            "node_id": node,
            "checkpoints": [
                {
                    **item.to_dict(),
                    "turn_id": item.trace_id,
                    "working_path": item.worktree,
                    "files": list(item.changed_paths),
                }
                for item in records
            ],
        }

    def preview_checkpoint(
        self,
        node_id: str,
        checkpoint_id: str,
        graph_id: str = "",
        session_id: str = "",
        path: list[str] | None = Query(default=None),
        paths: list[str] | None = Query(default=None),
        request: Request = None,
    ) -> dict[str, Any]:
        del session_id
        graph, node, _, service = self._resolve_node_checkpoint_context(node_id, graph_id, request)
        selected_paths: list[str] | None = None
        combined: list[str] = []
        if isinstance(path, (list, tuple)):
            combined.extend(str(p) for p in path)
        if isinstance(paths, (list, tuple)):
            combined.extend(str(p) for p in paths)
        if combined:
            selected_paths = combined
        try:
            preview = service.preview_restore(checkpoint_id, paths=selected_paths)
        except CheckpointNotFoundError as exc:
            raise HTTPException(404, str(exc)) from exc
        except (ShadowSnapshotError, ValueError, OSError) as exc:
            raise HTTPException(422, str(exc)) from exc
        payload = preview.to_dict()
        return {
            "graph_id": graph,
            "node_id": node,
            **payload,
            "can_restore": not preview.has_conflicts,
            "changes": payload["entries"],
        }

    def restore_checkpoint(
        self,
        node_id: str,
        checkpoint_id: str,
        body: CheckpointRestoreBody | None = None,
        graph_id: str = "",
        session_id: str = "",
        request: Request = None,
    ) -> dict[str, Any]:
        del session_id
        graph, node, config, service = self._resolve_node_checkpoint_context(
            node_id, graph_id, request, require_owner=True,
        )
        if str(config.get("state") or "") == "working" or bool(inflight_sessions(config)):
            raise HTTPException(409, "Cannot restore turn checkpoint while node is running.")
        try:
            record = service.get_checkpoint(checkpoint_id)
            if record is None:
                raise CheckpointNotFoundError(f"Turn checkpoint not found: {checkpoint_id}")
            result = service.restore_checked(record, paths=body.paths if body is not None else None)
        except CheckpointNotFoundError as exc:
            raise HTTPException(404, str(exc)) from exc
        except (ShadowSnapshotError, ValueError, OSError) as exc:
            raise HTTPException(422, str(exc)) from exc

        log_event = getattr(self.graph_runtime, "_log_graph_event", None)
        if callable(log_event):
            log_event(
                graph,
                "turn_checkpoint_restored",
                node_instance_id=node,
                checkpoint_id=record.checkpoint_id,
                trace_id=record.trace_id,
                restored_count=len(result.restored),
                conflict_count=len(result.conflicts),
            )
        return {
            "graph_id": graph,
            "node_id": node,
            "checkpoint_id": record.checkpoint_id,
            "trace_id": record.trace_id,
            **result.to_dict(),
        }


__all__ = ["CheckpointRestoreBody", "TurnCheckpointApi"]
