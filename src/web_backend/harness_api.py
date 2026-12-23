from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from functools import partial

from fastapi import HTTPException, Request
from pydantic import BaseModel, ConfigDict
from typing import Literal
import os

from src.harness.acp_targets import TARGETS
from src.harness.file_lock import HarnessBusyError
from src.harness.install_manager import HarnessExecutableNotFound, check_installation
from src.harness.jobs import HarnessJobs
from src.harness.plugins import list_harness_plugins, operate_harness_plugin
from src.harness.registry import AGENTPARK_ACP, DESCRIPTORS, INSTALLATIONS, descriptor
from src.harness.terminal_launch import launch_harness_terminal
from .acp_access import require_acp_catalog_access
from .domain_base import DomainBase
from .request_access import has_owner_access
from .shared import _read_json_dict
from src.harness.contracts import HarnessContext
from src.harness.process_manager import HarnessProcesses


class HarnessOperation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["install", "upgrade", "uninstall", "prepare_runtime"]


class AcpDiscovery(BaseModel):
    model_config = ConfigDict(extra="forbid")
    config: dict
    change: tuple[str, str | bool] | None = None


class AcpTargetOption(BaseModel):
    value: str
    label: str
    status: Literal["ready", "busy", "error"]
    error: str


class AcpTargetList(BaseModel):
    targets: list[AcpTargetOption]


class HarnessProcessOperation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["start", "stop"]


class HarnessProcessStopRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    process_id: str = ""
    graph_id: str = ""
    node_id: str = ""
    session_id: str = ""


class HarnessPluginOperation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["install", "uninstall", "enable", "disable", "update"]
    target: str
    profile: str = ""
    locale: str = ""


class HarnessTerminalLaunchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    cwd: str = ""
    profile: str = ""


class HarnessApiDomain(DomainBase):
    def __init__(self, core):
        super().__init__(core)
        self._jobs = HarnessJobs()

    @staticmethod
    def _require_owner(request: Request | None):
        if not has_owner_access(request):
            raise HTTPException(403, "Harness management requires workspace owner access.")

    def acp_targets(self, request: Request) -> AcpTargetList:
        self.core.access_api.require_developer(request)
        with ThreadPoolExecutor(max_workers=5) as pool:
            installations = list(pool.map(check_installation, TARGETS))
        return AcpTargetList(targets=[
            AcpTargetOption(value=key, label=target.label, status=info["status"], error=info["error"])
            for (key, target), info in zip(TARGETS.items(), installations, strict=True)
            if info["status"] != "missing" and (key != AGENTPARK_ACP.id or has_owner_access(request))
        ])

    def acp_controls(self, payload: AcpDiscovery, request: Request):
        self.core.access_api.require_developer(request)
        from src.harness.acp_controls import discover
        require_acp_catalog_access(payload.config.get("target"), request)
        try:
            return {"fields": discover(payload.config, payload.change)}
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        except (RuntimeError, OSError) as exc:
            raise HTTPException(503, str(exc)) from exc

    def list_harnesses(self, request: Request):
        self._require_owner(request)
        with ThreadPoolExecutor(max_workers=5) as pool:
            harnesses = list(pool.map(partial(check_installation, include_updates=True), [item.id for item in INSTALLATIONS]))
        return {"harnesses": harnesses, "jobs": self._jobs.list()}

    def check_harness(self, harness_id: str, request: Request):
        self._require_owner(request)
        try:
            descriptor(harness_id)
        except ValueError as exc:
            raise HTTPException(404, str(exc)) from exc
        return check_installation(harness_id, include_updates=True)

    def operate_harness(self, harness_id: str, payload: HarnessOperation, request: Request):
        self._require_owner(request)
        try:
            return self._jobs.start(harness_id, payload.action)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(409, str(exc)) from exc

    def get_job(self, job_id: str, request: Request):
        self._require_owner(request)
        try:
            return self._jobs.get(job_id)
        except KeyError as exc:
            raise HTTPException(404, "Harness installation job not found.") from exc

    def list_plugins(self, harness_id: str, request: Request, profile: str = "", locale: str = ""):
        self._require_owner(request)
        try:
            descriptor(harness_id)
        except ValueError as exc:
            raise HTTPException(404, str(exc)) from exc
        try:
            return list_harness_plugins(harness_id, profile=profile, locale=locale)
        except HarnessBusyError as exc:
            raise HTTPException(409, str(exc)) from exc
        except HarnessExecutableNotFound as exc:
            raise HTTPException(400, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        except (RuntimeError, OSError, TimeoutError) as exc:
            raise HTTPException(502, str(exc)) from exc

    def operate_plugin(self, harness_id: str, payload: HarnessPluginOperation, request: Request):
        self._require_owner(request)
        try:
            descriptor(harness_id)
        except ValueError as exc:
            raise HTTPException(404, str(exc)) from exc
        try:
            return operate_harness_plugin(
                harness_id,
                payload.action,
                payload.target,
                profile=payload.profile,
                locale=payload.locale,
            )
        except HarnessBusyError as exc:
            raise HTTPException(409, str(exc)) from exc
        except HarnessExecutableNotFound as exc:
            raise HTTPException(400, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        except (RuntimeError, OSError, TimeoutError) as exc:
            raise HTTPException(502, str(exc)) from exc

    def launch_terminal(
        self,
        harness_id: str,
        request: Request,
        payload: HarnessTerminalLaunchRequest | None = None,
    ):
        self._require_owner(request)
        try:
            descriptor(harness_id)
        except ValueError as exc:
            raise HTTPException(404, str(exc)) from exc
        body = payload or HarnessTerminalLaunchRequest()
        try:
            return launch_harness_terminal(harness_id, cwd=body.cwd, profile=body.profile)
        except HarnessBusyError as exc:
            raise HTTPException(409, str(exc)) from exc
        except HarnessExecutableNotFound as exc:
            raise HTTPException(400, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        except (RuntimeError, OSError) as exc:
            raise HTTPException(502, str(exc)) from exc

    def list_processes(self, harness_id: str, request: Request):
        self._require_owner(request)
        try:
            descriptor(harness_id)
        except ValueError as exc:
            raise HTTPException(404, str(exc)) from exc
        return {"processes": HarnessProcesses.instance().list(harness_id)}

    def stop_process(self, harness_id: str, payload: HarnessProcessStopRequest, request: Request):
        self._require_owner(request)
        try:
            descriptor(harness_id)
        except ValueError as exc:
            raise HTTPException(404, str(exc)) from exc
        manager = HarnessProcesses.instance()
        stopped = False
        try:
            if payload.process_id.strip():
                stopped = manager.stop_process_by_id(payload.process_id.strip())
            elif payload.node_id.strip():
                _, context = self._process_target(payload.node_id.strip(), payload.graph_id.strip())
                session_id = payload.session_id.strip()
                if session_id and session_id != "default":
                    from src.node_storage.node_session_store import session_directory
                    sess_dir = session_directory(context.config_path, session_id)
                    manager.stop(sess_dir)
                else:
                    manager.stop_under(context.node_directory)
                stopped = True
            else:
                raise HTTPException(400, "Specify process_id or node_id to stop.")
        except HTTPException:
            raise
        except (RuntimeError, ValueError, OSError) as exc:
            raise HTTPException(409, str(exc)) from exc
        return {
            "harness_id": harness_id,
            "stopped": stopped,
            "processes": manager.list(harness_id),
        }

    def cleanup_idle_processes(self, harness_id: str, request: Request):
        self._require_owner(request)
        try:
            descriptor(harness_id)
        except ValueError as exc:
            raise HTTPException(404, str(exc)) from exc
        manager = HarnessProcesses.instance()
        try:
            closed_count = manager.cleanup_idle(harness_id)
        except (RuntimeError, ValueError, OSError) as exc:
            raise HTTPException(409, str(exc)) from exc
        return {
            "harness_id": harness_id,
            "closed_count": closed_count,
            "processes": manager.list(harness_id),
        }

    def _process_target(self, node_id, graph_id):
        graph = self.graph_runtime._sanitize_graph_id(graph_id)
        node = self.graph_runtime._resolve_existing_node_id(graph, node_id)
        path = self.graph_runtime._node_config_path(node, graph)
        config = _read_json_dict(path)
        harness_id = next((item.id for item in DESCRIPTORS if item.node_type == config.get("type_id")), None)
        if config.get("type_id") == "acp_agent_node":
            harness_id = "acp_agent"
        if harness_id is None:
            raise HTTPException(400, "This node is not a Harness.")
        if config.get("_delete_requested"):
            raise HTTPException(409, "Node is being deleted.")
        return harness_id, HarnessContext(path, os.path.dirname(path),
            {"graph_id": graph, "node_instance_id": node, "access_role": "developer"})

    def process_status(self, node_id: str, request: Request, graph_id: str = ""):
        self._require_owner(request)
        harness_id, context = self._process_target(node_id, graph_id)
        return {"harness_id": harness_id, "graph_id": context.values["graph_id"],
                "node_id": context.values["node_instance_id"],
                **HarnessProcesses.instance().status_tree(context.node_directory)}

    def graph_processes(self, graph_id: str, request: Request, node_ids: str = ""):
        self._require_owner(request)
        graph = self.graph_runtime._sanitize_graph_id(graph_id)
        if hasattr(self.core, "graph_api"):
            self.core.graph_api.require_graph_visible(graph, request)
        requested = [item.strip() for item in str(node_ids or "").split(",") if item.strip()]
        if not requested:
            graph_dir = self.graph_runtime._graph_dir(graph) if hasattr(self.graph_runtime, "_graph_dir") else ""
            if graph_dir and os.path.isdir(graph_dir):
                requested = [
                    entry for entry in sorted(os.listdir(graph_dir))
                    if os.path.isfile(os.path.join(graph_dir, entry, "config.json"))
                ]
        targets: list[tuple[str, str, str]] = []
        seen: set[str] = set()
        for raw_node_id in requested:
            try:
                node = self.graph_runtime._resolve_existing_node_id(graph, raw_node_id)
            except HTTPException:
                continue
            if node in seen:
                continue
            seen.add(node)
            path = self.graph_runtime._node_config_path(node, graph)
            config = _read_json_dict(path)
            if not config or config.get("_delete_requested"):
                continue
            harness_id = next((item.id for item in DESCRIPTORS if item.node_type == config.get("type_id")), None)
            if config.get("type_id") == "acp_agent_node":
                harness_id = "acp_agent"
            if harness_id is None:
                continue
            targets.append((node, harness_id, os.path.dirname(path)))
        manager = HarnessProcesses.instance()
        dirs = [node_dir for _, _, node_dir in targets]
        if hasattr(manager, "status_trees"):
            statuses = manager.status_trees(dirs)
        else:
            statuses = {node_dir: manager.status_tree(node_dir) for node_dir in dirs}
        return {
            "graph_id": graph,
            "processes": [
                {"harness_id": harness_id, "graph_id": graph, "node_id": node, **statuses[node_dir]}
                for node, harness_id, node_dir in targets
            ],
        }

    def control_process(self, node_id: str, payload: HarnessProcessOperation,
                        request: Request, graph_id: str = ""):
        self._require_owner(request)
        harness_id, context = self._process_target(node_id, graph_id)
        manager = HarnessProcesses.instance()
        try:
            if payload.action == "start":
                manager.execute(harness_id, context)
            else:
                manager.stop_under(context.node_directory)
        except (RuntimeError, ValueError, OSError) as exc:
            raise HTTPException(409, str(exc)) from exc
        return {"harness_id": harness_id, "graph_id": context.values["graph_id"],
                "node_id": context.values["node_instance_id"], **manager.status_tree(context.node_directory)}
