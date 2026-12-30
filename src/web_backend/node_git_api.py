"""Authorized, node-scoped Git operations on local or remote workspaces."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
import uuid

from fastapi import HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from src.node_storage.node_session_store import resolve_implicit_session, session_directory
from src.remote_workspace.routing import remote_workspace_target
from src.runtime_context.agent_environment_context import (
    resolve_agent_configured_working_path,
    resolve_agent_working_directory,
)
from src.workspace_git import (
    GitCommandError,
    GitConflictError,
    GitOperationRequest,
    GitWorkspaceError,
    execute_git_operation,
    unwrap_git_envelope,
)
from src.workspace_git.contracts import GitDiffScope, GitIgnoreTarget, PerforceConnectionConfig, VcsProvider

from .service_host import HostBoundService
from .shared import _read_json_dict, _write_json_dict


SUPPORTED_GIT_NODE_TYPES = frozenset({"agent_node", "codex_node", "claude_node", "acp_agent_node"})
_NETWORK_ACTIONS = frozenset({"fetch", "pull", "push"})


class GitFileWriteBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    path: str
    content: str
    expected_sha256: str
    vcs: VcsProvider = "auto"


class GitActionBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: str
    vcs: VcsProvider = "auto"
    path: str = ""
    paths: list[str] = Field(default_factory=list)
    scope: GitDiffScope = "unstaged"
    ignore_target: GitIgnoreTarget = "file"
    all: bool = False
    message: str = ""
    remote_name: str = ""
    remote_url: str = ""
    p4_config: PerforceConnectionConfig | None = None


def _read_saved_p4_config(config: dict) -> PerforceConnectionConfig | None:
    raw = config.get("p4_config")
    if not isinstance(raw, dict):
        return None
    cleaned = PerforceConnectionConfig(
        p4port=str(raw.get("p4port") or "").strip(),
        p4user=str(raw.get("p4user") or "").strip(),
        p4client=str(raw.get("p4client") or "").strip(),
    )
    if not (cleaned.p4port or cleaned.p4user or cleaned.p4client):
        return None
    return cleaned


def _validate_p4_field(value: str, label: str) -> str:
    cleaned = str(value or "").strip()
    if any(ch in cleaned for ch in ("\r", "\n", "\x00")):
        raise HTTPException(422, f"{label} cannot contain line breaks.")
    if cleaned.startswith("-"):
        raise HTTPException(422, f"{label} cannot start with '-'.")
    return cleaned


class NodeGitApi(HostBoundService):
    def _resolve_node_context(self, node_id: str, graph_id: str, request: Request | None):
        self.core.access_api.require_developer(request)
        graph = self.graph_runtime._sanitize_graph_id(graph_id)
        self.core.graph_api.require_graph_visible(graph, request)
        node = self.graph_runtime._resolve_existing_node_id(graph, node_id)
        self.core.node_ops.require_node_visible(node, graph, request)
        path = self.graph_runtime._node_config_path(node, graph)
        if not path or not Path(path).is_file():
            raise HTTPException(404, "node instance not found")
        config = _read_json_dict(path)
        if config.get("type_id") not in SUPPORTED_GIT_NODE_TYPES:
            raise HTTPException(422, "This node does not support Git workspace operations.")
        session_id = resolve_implicit_session(path)["id"]
        agent = SimpleNamespace(
            config={
                **config,
                "graph_id": graph,
                "node_directory": str(session_directory(path, session_id)),
            }
        )
        return path, config, agent

    def _dispatch(
        self,
        node_id: str,
        graph_id: str,
        request: Request | None,
        git_request: GitOperationRequest,
    ) -> tuple[dict, dict, bool]:
        path, config, agent = self._resolve_node_context(node_id, graph_id, request)
        if git_request.p4_config is None:
            saved_p4 = _read_saved_p4_config(config)
            if saved_p4 is not None:
                git_request = git_request.model_copy(update={"p4_config": saved_p4})
        try:
            agent.config["working_path"] = resolve_agent_configured_working_path(agent)
            target = remote_workspace_target(agent, "read_file")
            if target is not None:
                remote = self.core.remote_workspace_api
                worker = remote._wait_online(target.worker_id, 3)
                if "workspace_git" not in worker.get("capabilities", []):
                    raise GitWorkspaceError("目标设备尚不支持 Git 视图，请更新该设备的 AgentPark 或 Remote。")
                timeout_seconds = 100 if git_request.action in _NETWORK_ACTIONS else 35
                raw_result = remote._execute(
                    {
                        "task_id": uuid.uuid4().hex,
                        "worker_id": target.worker_id,
                        "tool_name": "workspace_git",
                        "working_path": target.working_path,
                        "arguments": git_request.model_dump(),
                        "timeout_seconds": timeout_seconds,
                    }
                )
                return unwrap_git_envelope(raw_result), config, True

            if config["type_id"] == "acp_agent_node":
                from src.harness.acp_sessions import resolve_acp_working_directory

                root = resolve_acp_working_directory(path, config)
            elif config["type_id"] != "agent_node":
                from .cli_session_runtime import _working_directory

                root = _working_directory(config)
            else:
                root = resolve_agent_working_directory(agent)
            return execute_git_operation(root, git_request), config, False
        except PermissionError as exc:
            raise HTTPException(403, str(exc)) from exc
        except GitConflictError as exc:
            raise HTTPException(409, str(exc)) from exc
        except GitCommandError as exc:
            detail = _format_command_error(exc)
            raise HTTPException(409, detail) from exc
        except GitWorkspaceError as exc:
            raise HTTPException(422, str(exc)) from exc
        except (LookupError, ConnectionError, RuntimeError, TimeoutError) as exc:
            raise HTTPException(409, str(exc)) from exc
        except (OSError, ValueError) as exc:
            raise HTTPException(422, str(exc)) from exc

    def get_node_git_status(
        self,
        node_id: str,
        graph_id: str = "",
        vcs: VcsProvider = Query(default="auto"),
        request: Request = None,
    ):
        data, config, is_remote = self._dispatch(
            node_id, graph_id, request, GitOperationRequest(action="status", vcs=vcs)
        )
        return {
            **data,
            "p4_config": (_read_saved_p4_config(config) or PerforceConnectionConfig()).model_dump(),
            "remote_enabled": is_remote,
            "remote_worker_id": str(config.get("remote_worker_id") or "") if is_remote else "",
            "node_working": str(config.get("state") or "") == "working",
        }

    def get_node_git_diff(
        self,
        node_id: str,
        path: str = Query(...),
        scope: GitDiffScope = Query(default="unstaged"),
        vcs: VcsProvider = Query(default="auto"),
        graph_id: str = "",
        request: Request = None,
    ):
        data, _, _ = self._dispatch(
            node_id,
            graph_id,
            request,
            GitOperationRequest(action="diff", vcs=vcs, path=path, scope=scope),
        )
        return data

    def get_node_git_history(
        self,
        node_id: str,
        limit: int = Query(default=80, ge=1, le=200),
        skip: int = Query(default=0, ge=0),
        vcs: VcsProvider = Query(default="auto"),
        graph_id: str = "",
        request: Request = None,
    ):
        data, _, _ = self._dispatch(
            node_id,
            graph_id,
            request,
            GitOperationRequest(action="history", vcs=vcs, limit=limit, skip=skip),
        )
        return data

    def get_node_git_commit_detail(
        self,
        node_id: str,
        commit: str = Query(...),
        vcs: VcsProvider = Query(default="auto"),
        graph_id: str = "",
        request: Request = None,
    ):
        data, _, _ = self._dispatch(
            node_id,
            graph_id,
            request,
            GitOperationRequest(action="commit_detail", vcs=vcs, commit=commit),
        )
        return data

    def get_node_git_commit_diff(
        self,
        node_id: str,
        commit: str = Query(...),
        path: str = Query(...),
        original_path: str = Query(default=""),
        vcs: VcsProvider = Query(default="auto"),
        graph_id: str = "",
        request: Request = None,
    ):
        data, _, _ = self._dispatch(
            node_id,
            graph_id,
            request,
            GitOperationRequest(
                action="commit_diff",
                vcs=vcs,
                commit=commit,
                path=path,
                original_path=original_path,
            ),
        )
        return data

    def read_node_git_file(
        self,
        node_id: str,
        path: str = Query(...),
        vcs: VcsProvider = Query(default="auto"),
        graph_id: str = "",
        request: Request = None,
    ):
        data, _, _ = self._dispatch(
            node_id,
            graph_id,
            request,
            GitOperationRequest(action="read_file", vcs=vcs, path=path),
        )
        return data

    def write_node_git_file(
        self,
        node_id: str,
        body: GitFileWriteBody,
        vcs: VcsProvider = Query(default="auto"),
        graph_id: str = "",
        request: Request = None,
    ):
        effective_vcs = body.vcs if body.vcs != "auto" else vcs
        data, _, _ = self._dispatch(
            node_id,
            graph_id,
            request,
            GitOperationRequest(
                action="write_file",
                vcs=effective_vcs,
                path=body.path,
                content=body.content,
                expected_sha256=body.expected_sha256,
            ),
        )
        return data

    def run_node_git_action(
        self,
        node_id: str,
        body: GitActionBody,
        vcs: VcsProvider = Query(default="auto"),
        graph_id: str = "",
        request: Request = None,
    ):
        effective_vcs = body.vcs if body.vcs != "auto" else vcs
        if body.action == "set_p4_config":
            path, config, _ = self._resolve_node_context(node_id, graph_id, request)
            incoming = body.p4_config or PerforceConnectionConfig()
            cleaned = PerforceConnectionConfig(
                p4port=_validate_p4_field(incoming.p4port, "P4PORT"),
                p4user=_validate_p4_field(incoming.p4user, "P4USER"),
                p4client=_validate_p4_field(incoming.p4client, "P4CLIENT"),
            )
            if cleaned.p4port or cleaned.p4user or cleaned.p4client:
                config["p4_config"] = cleaned.model_dump()
            else:
                config.pop("p4_config", None)
            _write_json_dict(path, config)
            status = self.get_node_git_status(node_id, graph_id=graph_id, vcs="perforce", request=request)
            return {
                "ok": True,
                "action": "set_p4_config",
                "summary": "Perforce connection settings updated.",
                "stdout": "",
                "stderr": "",
                "status": status,
            }

        allowed = {
            "stage",
            "unstage",
            "discard",
            "ignore",
            "untrack",
            "commit",
            "fetch",
            "pull",
            "push",
            "set_remote_url",
        }
        if body.action not in allowed:
            raise HTTPException(422, f"Unsupported VCS action: {body.action}")
        git_request = GitOperationRequest(
            action=body.action,
            vcs=effective_vcs,
            path=body.path,
            paths=body.paths,
            scope=body.scope,
            ignore_target=body.ignore_target,
            all=body.all,
            message=body.message,
            remote_name=body.remote_name,
            remote_url=body.remote_url,
            p4_config=body.p4_config,
        )
        data, config, is_remote = self._dispatch(node_id, graph_id, request, git_request)
        if isinstance(data.get("status"), dict):
            data["status"] = {
                **data["status"],
                "p4_config": (_read_saved_p4_config(config) or PerforceConnectionConfig()).model_dump(),
                "remote_enabled": is_remote,
                "remote_worker_id": str(config.get("remote_worker_id") or "") if is_remote else "",
                "node_working": str(config.get("state") or "") == "working",
            }
        return data


def _format_command_error(exc: GitCommandError) -> str:
    parts = [text.strip() for text in (exc.stderr, exc.stdout) if text and text.strip()]
    if parts:
        return "\n".join(parts)
    return str(exc) or f"git exited with code {exc.returncode}"
