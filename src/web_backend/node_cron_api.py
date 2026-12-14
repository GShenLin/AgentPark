"""Owner-only API for the same node schedules managed by the Cron skill."""
from contextlib import contextmanager
from pathlib import Path
import time

from fastapi import HTTPException, Query, Request

from src.cron.attachments import resolve_uploaded_attachment
from src.cron.repository import CronConflict, CronJobNotFound, CronRepository
from src.cron.schedule import CreateJob, CronWorkspace, UpdateJob
from src.remote_workspace.routing import remote_workspace_enabled

from src.node_storage.node_config_service import node_config_service
from .request_access import has_owner_access
from src.node_storage.runtime_paths import _get_uploads_dir
from .service_host import HostBoundService


@contextmanager
def _job_errors():
    try:
        yield
    except CronJobNotFound as exc:
        raise HTTPException(404, str(exc)) from exc
    except CronConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


class NodeCronApi(HostBoundService):
    def _scope(self, node_id: str, graph_id: str, request: Request) -> tuple[str, Path, dict]:
        if not has_owner_access(request):
            raise HTTPException(403, "scheduled tasks require owner access")
        graph = self.graph_runtime._sanitize_graph_id(graph_id)
        node = self.graph_runtime._resolve_existing_node_id(graph, node_id)
        path = Path(self.graph_runtime._node_config_path(node, graph))
        if not path.is_file():
            raise HTTPException(404, "node instance not found")
        config = node_config_service.read_strict(str(path))
        if config.get("type_id") != "agent_node":
            raise HTTPException(422, "scheduled tasks require an Agent node")
        if config.get("_delete_requested"):
            raise HTTPException(409, "node is being deleted or moved")
        return node, path.parent.parent, config

    def list_node_schedules(self, node_id: str, request: Request, graph_id: str = "") -> dict:
        node, directory, _ = self._scope(node_id, graph_id, request)
        if not (directory / "cron.sqlite3").is_file():
            return {"jobs": [], "recent_runs": []}
        return CronRepository(directory).list(node)

    def create_node_schedule(self, node_id: str, payload: CreateJob, request: Request, graph_id: str = "") -> dict:
        node, directory, config = self._scope(node_id, graph_id, request)
        role = self.core.access_api.message_access_metadata(request)["_access_role"]
        with _job_errors():
            if payload.workspace is not None:
                validate_workspace(payload.workspace, config)
            uploads = Path(_get_uploads_dir())
            payload.attachments = [resolve_uploaded_attachment(file, uploads) for file in payload.attachments]
            return CronRepository(directory).create(node, payload, role, time.time())

    def update_node_schedule(self, node_id: str, payload: UpdateJob, request: Request, graph_id: str = "") -> dict:
        node, directory, config = self._scope(node_id, graph_id, request)
        role = self.core.access_api.message_access_metadata(request)["_access_role"]
        with _job_errors():
            if payload.workspace is not None:
                validate_workspace(payload.workspace, config)
            if payload.attachments is not None:
                uploads = Path(_get_uploads_dir())
                payload.attachments = [resolve_uploaded_attachment(file, uploads) for file in payload.attachments]
            return CronRepository(directory).update(node, payload, role, time.time())

    def delete_node_schedule(self, node_id: str, job_id: str, request: Request,
                             expected_revision: int = Query(ge=1), graph_id: str = "") -> dict:
        node, directory, _ = self._scope(node_id, graph_id, request)
        with _job_errors():
            CronRepository(directory).delete(node, job_id, expected_revision, time.time())
        return {"deleted": job_id}


def validate_workspace(workspace: CronWorkspace, config: dict) -> None:
    workspace.path = workspace.path_for(
        remote_enabled=remote_workspace_enabled(config.get("remote_enabled")),
        worker_id=str(config.get("remote_worker_id") or "").strip(),
    )
