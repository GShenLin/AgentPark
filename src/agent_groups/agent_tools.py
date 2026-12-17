"""Bind simplified leader/member group tools to a node identity and its current session.

No tool accepts an actor or graph identity from the model. Membership and leader
authorization are verified inside every domain transaction, including in-flight runs.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .contracts import Contract
from .delegation import (
    AskGroupLeader,
    DispatchGroupTask,
    GroupDelegation,
    ListGroupTasks,
    ReportGroupTaskResult,
    inspect_group_members,
)
from .repository import GroupRepository
from .settings import GroupSettings, read_group_settings


class ListGroup(Contract):
    """Empty argument contract for listGroup."""


class GroupAgentTools:
    def __init__(
        self,
        graph_directory: Path,
        repository: GroupRepository,
        group_id: str,
        node_id: str,
        *,
        graph_id: str = "default",
        session_id: str = "default",
        active_dispatch_id: str = "",
        access_role: str = "developer",
        runtime: Any = None,
    ):
        self.graph_dir = graph_directory
        self.repo = repository
        self.delegation = GroupDelegation(graph_directory, repository)
        self.group_id = group_id
        self.node_id = node_id
        self.graph_id = graph_id or graph_directory.name
        self.session_id = str(session_id or "default").strip() or "default"
        self.active_dispatch_id = str(active_dispatch_id or "").strip()
        self.access_role = "nondeveloper" if access_role == "nondeveloper" else "developer"
        self.runtime = runtime

    def list_group(self, **arguments):
        ListGroup.model_validate(arguments)
        if self.runtime is not None:
            return self.runtime.list_group(self.graph_id, self.node_id, session_id=self.session_id)
        return self.delegation.list_group(self.group_id, self.node_id, session_id=self.session_id)

    def dispatch_group_task(self, **arguments):
        command = DispatchGroupTask.model_validate(arguments)
        if self.runtime is not None:
            return self.runtime.dispatch_task(
                self.graph_id,
                self.node_id,
                self.session_id,
                command,
                access_role=self.access_role,
            )
        dispatch = self.delegation.create_dispatch(
            self.group_id,
            self.node_id,
            self.session_id,
            command,
            access_role=self.access_role,
        )
        return {"ok": True, "task": dispatch.model_dump()}

    def list_group_tasks(self, **arguments):
        command = ListGroupTasks.model_validate(arguments)
        if self.runtime is not None:
            return self.runtime.list_tasks(self.graph_id, self.node_id, command)
        return self.delegation.list_tasks(self.group_id, self.node_id, command)

    def report_group_task_result(self, **arguments):
        command = ReportGroupTaskResult.model_validate(arguments)
        if self.runtime is not None:
            return self.runtime.report_result(
                self.graph_id,
                self.node_id,
                command,
                member_session_id=self.session_id,
                active_dispatch_id=self.active_dispatch_id,
                reported_by_tool=True,
            )
        dispatch, should_deliver = self.delegation.record_result(
            self.group_id,
            self.node_id,
            command,
            member_session_id=self.session_id,
            active_dispatch_id=self.active_dispatch_id,
            reported_by_tool=True,
        )
        return {"ok": True, "task": dispatch.model_dump(), "feedback_delivered": should_deliver}

    def ask_group_leader(self, **arguments):
        command = AskGroupLeader.model_validate(arguments)
        if self.runtime is not None:
            return self.runtime.ask_leader(
                self.graph_id,
                self.node_id,
                command,
                member_session_id=self.session_id,
                active_dispatch_id=self.active_dispatch_id,
            )
        group, dispatch, help_request = self.delegation.record_help_request(
            self.group_id,
            self.node_id,
            command,
            member_session_id=self.session_id,
            active_dispatch_id=self.active_dispatch_id,
        )
        return {
            "ok": True,
            "leader_id": group.leader_id,
            "help_request": help_request.model_dump(),
            "task": dispatch.model_dump() if dispatch is not None else None,
            "delivered": False,
        }

    def tool_definitions(self, *, is_leader: bool | None = None, settings: GroupSettings | None = None):
        resolved_settings = settings if settings is not None else read_group_settings()
        if is_leader is None:
            group = self.repo.get(self.group_id, self.node_id)
            is_leader = group.leader_id == self.node_id
        if is_leader:
            items = [
                ("listGroup", ListGroup, self.list_group),
                ("dispatchGroupTask", DispatchGroupTask, self.dispatch_group_task),
                ("listGroupTasks", ListGroupTasks, self.list_group_tasks),
            ]
        else:
            items = [
                ("listGroup", ListGroup, self.list_group),
                ("askGroupLeader", AskGroupLeader, self.ask_group_leader),
                ("reportGroupTaskResult", ReportGroupTaskResult, self.report_group_task_result),
            ]
        return [
            (name, contract, function, getattr(resolved_settings.tool_prompts, name))
            for name, contract, function in items
        ]

    def register(self, registry, *, is_leader: bool, settings: GroupSettings | None = None):
        for name, contract, function, description in self.tool_definitions(is_leader=is_leader, settings=settings):
            registry.register_external_tool({
                "type": "function",
                "function": {
                    "name": name,
                    "description": description,
                    "parameters": contract.model_json_schema(),
                },
            }, function)


def resolve_member_group(node_directory: str | Path, node_id: str, *, access_role: str = "developer"):
    if not node_directory or not node_id:
        return None
    graph_directory = Path(node_directory).resolve().parent
    if not (graph_directory / "groups.sqlite3").is_file():
        return None
    repository = GroupRepository(graph_directory, access_role=access_role)
    group = repository.member_group(node_id)
    if group is None:
        return None
    return repository, group


def build_member_group_context_prompt(
    graph_directory: str | Path,
    group_id: str,
    node_id: str,
    *,
    session_id: str = "default",
    active_dispatch_id: str = "",
    access_role: str = "developer",
    settings: GroupSettings | None = None,
) -> str:
    if not graph_directory or not group_id or not node_id:
        return ""
    graph_dir = Path(graph_directory).resolve()
    if not (graph_dir / "groups.sqlite3").is_file():
        return ""
    built = build_group_context_message(
        str(graph_dir / node_id),
        node_id,
        session_id=session_id,
        active_dispatch_id=active_dispatch_id,
        access_role=access_role,
        settings=settings,
    )
    return built[0] if built is not None else ""


def build_group_context_message(
    node_directory: str,
    node_id: str,
    *,
    session_id: str = "default",
    active_dispatch_id: str = "",
    access_role: str = "developer",
    settings: GroupSettings | None = None,
) -> tuple[str, dict[str, Any]] | None:
    """Return (formatted_prompt, group_snapshot) when node_id belongs to a board group."""
    if not node_directory:
        return None
    graph_directory = Path(node_directory).resolve().parent
    if not (graph_directory / "groups.sqlite3").is_file():
        return None
    repository = GroupRepository(graph_directory, access_role=access_role)
    group = repository.member_group(node_id)
    if group is None:
        return None
    resolved_settings = settings if settings is not None else read_group_settings()
    snapshot = inspect_group_members(
        graph_directory,
        repository,
        group.id,
        node_id,
        actor_session_id=session_id,
    )
    payload: dict[str, Any] = {
        "group_id": snapshot["group_id"],
        "group_name": snapshot["group_name"],
        "leader_id": snapshot["leader_id"],
        "is_leader": snapshot["is_leader"],
        "your_node_id": node_id,
        "your_session_id": session_id or "default",
        "members": [
            {
                "node_id": m["node_id"],
                "name": m["name"],
                "is_leader": m["is_leader"],
                "note": m["note"],
                "tools": m["tools"],
                "skills": m["skills"],
                "state": m["state"],
            }
            for m in snapshot["members"]
        ],
    }
    if active_dispatch_id:
        payload["active_task_id"] = active_dispatch_id
    elif not snapshot["is_leader"]:
        delegation = GroupDelegation(graph_directory, repository)
        session_dispatch = (
            delegation.latest_session_dispatch(group.id, node_id, session_id, active_only=True)
            or delegation.latest_session_dispatch(group.id, node_id, session_id, active_only=False)
        )
        if session_dispatch is not None:
            payload["session_task"] = {
                "task_id": session_dispatch.id,
                "title": session_dispatch.title,
                "status": session_dispatch.status,
                "leader_session_id": session_dispatch.leader_session_id,
            }
    text = resolved_settings.context_prompt + "\n" + json.dumps(payload, ensure_ascii=False)
    return text, snapshot


def bind_group_tools(
    agent,
    *,
    node_directory: str,
    node_id: str,
    role: str,
    graph_id: str = "default",
    session_id: str = "default",
    active_dispatch_id: str = "",
    access_role: str = "developer",
    group_runtime: Any = None,
) -> bool:
    if not node_directory:
        return False
    graph_directory = Path(node_directory).resolve().parent
    if not (graph_directory / "groups.sqlite3").is_file():
        return False
    repository = GroupRepository(graph_directory, access_role=access_role)
    group = repository.member_group(node_id)
    if group is None:
        return False
    settings = read_group_settings()
    is_leader = group.leader_id == node_id
    GroupAgentTools(
        graph_directory,
        repository,
        group.id,
        node_id,
        graph_id=graph_id or graph_directory.name,
        session_id=session_id,
        active_dispatch_id=active_dispatch_id,
        access_role=access_role,
        runtime=group_runtime,
    ).register(agent.tools, is_leader=is_leader, settings=settings)
    built = build_group_context_message(
        node_directory,
        node_id,
        session_id=session_id,
        active_dispatch_id=active_dispatch_id,
        access_role=access_role,
        settings=settings,
    )
    if built is not None:
        agent.Message(role, built[0], persist=False)
    return True
