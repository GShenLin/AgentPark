"""Bind simplified leader/member group tools to a node identity and its current session.

No tool accepts an actor or graph identity from the model. Membership and leader
authorization are verified inside every domain transaction, including in-flight runs.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .contracts import Contract, GroupPermissionError
from .delegation import (
    AskGroupLeader,
    DispatchGroupTask,
    GroupDelegation,
    ListGroupTasks,
    ReportGroupTaskResult,
    inspect_group_members,
    inspect_node_groups,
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

    def _require_roles(self):
        led_group, parent_groups = self.repo.node_group_roles(self.node_id)
        if led_group is None and not parent_groups:
            # Recheck original bound group to preserve GroupPermissionError on membership revocation.
            self.repo.get(self.group_id, self.node_id)
        return led_group, parent_groups

    def list_group(self, **arguments):
        ListGroup.model_validate(arguments)
        if self.runtime is not None:
            return self.runtime.list_group(
                self.graph_id,
                self.node_id,
                session_id=self.session_id,
                active_dispatch_id=self.active_dispatch_id,
            )
        self._require_roles()
        return self.delegation.list_node_group(
            self.node_id,
            session_id=self.session_id,
            active_dispatch_id=self.active_dispatch_id,
        )

    def dispatch_group_task(self, **arguments):
        command = DispatchGroupTask.model_validate(arguments)
        if self.runtime is not None:
            return self.runtime.dispatch_task(
                self.graph_id,
                self.node_id,
                self.session_id,
                command,
                access_role=self.access_role,
                active_dispatch_id=self.active_dispatch_id,
            )
        led_group, _ = self._require_roles()
        if led_group is None:
            raise GroupPermissionError("only the group leader can dispatch tasks to members")
        dispatch = self.delegation.create_dispatch(
            led_group.id,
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
        self._require_roles()
        return self.delegation.list_node_tasks(self.node_id, command)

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
        _, parent_groups = self._require_roles()
        if not parent_groups:
            raise GroupPermissionError("only a group member with a superior leader can report task results")
        dispatch, should_deliver = self.delegation.record_node_result(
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
        _, parent_groups = self._require_roles()
        if not parent_groups:
            raise GroupPermissionError("group leader cannot ask themselves for help")
        group, dispatch, help_request = self.delegation.record_node_help_request(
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

    def tool_definitions(
        self,
        *,
        is_leader: bool | None = None,
        is_member: bool | None = None,
        settings: GroupSettings | None = None,
    ):
        resolved_settings = settings if settings is not None else read_group_settings()
        if is_leader is None or is_member is None:
            led_group, parent_groups = self.repo.node_group_roles(self.node_id)
            if is_leader is None:
                is_leader = led_group is not None
            if is_member is None:
                is_member = bool(parent_groups)
        items = [("listGroup", ListGroup, self.list_group)]
        if is_leader:
            items.extend([
                ("dispatchGroupTask", DispatchGroupTask, self.dispatch_group_task),
                ("listGroupTasks", ListGroupTasks, self.list_group_tasks),
            ])
        if is_member:
            items.extend([
                ("askGroupLeader", AskGroupLeader, self.ask_group_leader),
                ("reportGroupTaskResult", ReportGroupTaskResult, self.report_group_task_result),
            ])
        return [
            (name, contract, function, getattr(resolved_settings.tool_prompts, name))
            for name, contract, function in items
        ]

    def register(
        self,
        registry,
        *,
        is_leader: bool,
        is_member: bool | None = None,
        settings: GroupSettings | None = None,
    ):
        for name, contract, function, description in self.tool_definitions(
            is_leader=is_leader,
            is_member=is_member,
            settings=settings,
        ):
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
    led_group, parent_groups = repository.node_group_roles(node_id)
    if led_group is None and not parent_groups:
        return None
    resolved_settings = settings if settings is not None else read_group_settings()
    snapshot = inspect_node_groups(
        graph_directory,
        repository,
        node_id,
        actor_session_id=session_id,
        active_dispatch_id=active_dispatch_id,
    )

    def _compact_member(m: dict[str, Any]) -> dict[str, Any]:
        item: dict[str, Any] = {
            "node_id": m["node_id"],
            "name": m["name"],
            "is_leader": m["is_leader"],
            "note": m["note"],
            "tools": m["tools"],
            "skills": m["skills"],
            "state": m["state"],
        }
        if "sub_group" in m:
            item["sub_group"] = m["sub_group"]
        return item

    def _compact_parent(parent_snap: dict[str, Any]) -> dict[str, Any]:
        return {
            "group_id": parent_snap["group_id"],
            "group_name": parent_snap["group_name"],
            "leader_id": parent_snap["leader_id"],
            "leader_name": parent_snap["leader_name"],
            "members": [_compact_member(m) for m in parent_snap["members"]],
        }

    payload: dict[str, Any] = {
        "group_id": snapshot["group_id"],
        "group_name": snapshot["group_name"],
        "leader_id": snapshot["leader_id"],
        "is_leader": snapshot["is_leader"],
        "is_member": snapshot["is_member"],
        "your_node_id": node_id,
        "your_session_id": session_id or "default",
        "members": [_compact_member(m) for m in snapshot["members"]],
    }
    if "parent_group" in snapshot:
        payload["parent_group"] = _compact_parent(snapshot["parent_group"])
    if "parent_groups" in snapshot:
        payload["parent_groups"] = [_compact_parent(item) for item in snapshot["parent_groups"]]
    if active_dispatch_id:
        payload["active_task_id"] = active_dispatch_id
    elif parent_groups:
        delegation = GroupDelegation(graph_directory, repository)
        parent_ids = [group.id for group in parent_groups]
        session_dispatch = (
            delegation.latest_session_dispatch_across_groups(parent_ids, node_id, session_id, active_only=True)
            or delegation.latest_session_dispatch_across_groups(parent_ids, node_id, session_id, active_only=False)
        )
        if session_dispatch is not None:
            payload["session_task"] = {
                "task_id": session_dispatch.id,
                "group_id": session_dispatch.group_id,
                "leader_node_id": session_dispatch.leader_node_id,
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
    led_group, parent_groups = repository.node_group_roles(node_id)
    if led_group is None and not parent_groups:
        return False
    primary_group = led_group if led_group is not None else parent_groups[0]
    settings = read_group_settings()
    GroupAgentTools(
        graph_directory,
        repository,
        primary_group.id,
        node_id,
        graph_id=graph_id or graph_directory.name,
        session_id=session_id,
        active_dispatch_id=active_dispatch_id,
        access_role=access_role,
        runtime=group_runtime,
    ).register(
        agent.tools,
        is_leader=led_group is not None,
        is_member=bool(parent_groups),
        settings=settings,
    )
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
