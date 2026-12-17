"""HTTP boundary for graph-local collaboration. Agent tools use the domain directly."""
from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path

from fastapi import APIRouter, HTTPException, Query, Request

from src.agent_groups.contracts import (
    AssignGroupMember, CreateGroup, CreateGroupChat, CreateTask, GroupConflict, GroupError, GroupNotFound,
    GroupPermissionError, MoveMember, PublishMessage, UpdateGroup, UpdateTask, UpdateMemberRole, UpdatePlan, UpdateLeader,
)
from src.agent_groups.membership import GroupMembership
from src.agent_groups.messages import GroupMessages
from src.agent_groups.repository import GroupRepository
from src.agent_groups.tasks import GroupTasks
from src.agent_groups.delivery import GroupDelivery
from .request_access import has_owner_access
from src.node_storage.graph_grid_layout import graph_layout_lock
from src.node_storage.node_config_errors import NodeConfigNotFoundError, NodeConfigReadError
from src.node_storage.node_config_service import node_config_service
from src.node_storage.node_session_store import SESSION_NODE_TYPES
from .group_spatial_layout import read_group_layout
from src.agent_groups.spatial_membership import covered
from src.knowledge.node_access import validate_selection_update
from src.workspace_settings import get_workspace_root


def validate_knowledge_selection(ids: list[str], previous: list[str] | None = None) -> None:
    try:
        validate_selection_update(Path(get_workspace_root()), ids, previous if previous is not None else [])
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@contextmanager
def group_errors():
    try:
        yield
    except GroupNotFound as exc:
        raise HTTPException(404, str(exc)) from exc
    except GroupPermissionError as exc:
        raise HTTPException(403, str(exc)) from exc
    except GroupConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    except GroupError as exc:
        raise HTTPException(400, str(exc)) from exc


class GroupApi:
    def __init__(self, core):
        self.core = core

    def repository(self, graph_id: str, request: Request, *, write: bool = False) -> GroupRepository:
        safe = self.core.graph_runtime._sanitize_graph_id(graph_id)
        if safe != graph_id:
            raise HTTPException(400, "invalid graph id")
        self.core.graph_api.require_graph_visible(graph_id, request)
        role = self.core.access_api.message_access_metadata(request)["_access_role"] if write else "developer"
        with group_errors():
            return GroupRepository(Path(self.core.graph_runtime._graph_dir(graph_id)), access_role=role)

    def visible(self, graph_id: str, group, request: Request) -> bool:
        if has_owner_access(request):
            return True
        if group.private:
            return False
        return not any(self.core.node_ops._node_is_private(graph_id, member.node_id)
                       for member in group.members)

    def require_group(self, repo, graph_id: str, group_id: str, request: Request):
        with group_errors():
            group = repo.get(group_id)
        if not self.visible(graph_id, group, request):
            raise HTTPException(404, "group not found")
        return group

    def list_groups(self, graph_id: str, request: Request):
        repo = self.repository(graph_id, request)
        return {"groups": [g.model_dump() for g in repo.list() if self.visible(graph_id, g, request)]}

    def get_group(self, graph_id: str, group_id: str, request: Request):
        repo = self.repository(graph_id, request)
        return self.require_group(repo, graph_id, group_id, request)

    def list_chats(self, graph_id: str, request: Request):
        repo = self.repository(graph_id, request)
        return {"chats": [chat.model_dump() for chat in repo.list(kind="chat")
                          if self.visible(graph_id, chat, request)]}

    def create_chat(self, graph_id: str, payload: CreateGroupChat, request: Request):
        repo = self.repository(graph_id, request, write=True)

        def validate_members() -> bool:
            return self.validate_chat_members(graph_id, payload, request)

        with group_errors():
            return GroupMembership(repo).create(payload, validate_members=validate_members)

    def validate_chat_members(self, graph_id: str, payload: CreateGroupChat, request: Request) -> bool:
        private = False
        for member in payload.members:
            node_id = self.core.graph_runtime._sanitize_node_id(member.node_id)
            if node_id != member.node_id:
                raise HTTPException(400, "invalid node id")
            self.core.node_ops.require_node_visible(node_id, graph_id, request)
            if self.core.graph_runtime._resolve_existing_node_id(graph_id, node_id) != node_id:
                raise HTTPException(400, "group chat requires a canonical node id")
            config_path = self.core.graph_runtime._node_config_path(node_id, graph_id)
            try:
                config = node_config_service.read_persistent_strict(config_path)
            except NodeConfigNotFoundError as exc:
                raise HTTPException(404, "node instance not found") from exc
            except NodeConfigReadError as exc:
                raise HTTPException(500, str(exc)) from exc
            if config.get("type_id") not in SESSION_NODE_TYPES:
                raise HTTPException(422, f"此智能体不支持群聊：{node_id}")
            private = private or config.get("private") is True
        return private

    def create_group(self, graph_id: str, payload: CreateGroup, request: Request):
        repo = self.repository(graph_id, request, write=True)
        validate_knowledge_selection(payload.knowledge_ids)
        for member in payload.members:
            self.core.node_ops.require_node_visible(member.node_id, graph_id, request)
        private = any(self.core.node_ops._node_is_private(graph_id, m.node_id) for m in payload.members)
        with group_errors():
            return GroupMembership(repo).create(payload, private=private)

    def update_group(self, graph_id: str, group_id: str, payload: UpdateGroup, request: Request):
        repo = self.repository(graph_id, request, write=True)
        group = self.require_group(repo, graph_id, group_id, request)
        if payload.knowledge_ids is not None:
            validate_knowledge_selection(payload.knowledge_ids, group.knowledge_ids)
        with group_errors():
            if payload.bounds is not None:
                directory = self.core.graph_runtime._graph_dir(graph_id)
                with graph_layout_lock(directory):
                    layout = read_group_layout(directory, payload.bounds,
                        lambda node: self.core.node_ops._node_is_private(graph_id, node))
                    for node in layout:
                        if covered(payload.bounds, node):
                            self.core.node_ops.require_node_visible(node.node_id, graph_id, request)
                    return GroupMembership(repo).configure(group_id, payload.expected_revision,
                        name=payload.name, objective=payload.objective, bounds=payload.bounds, layout=layout,
                        knowledge_ids=payload.knowledge_ids)
            return GroupMembership(repo).configure(group_id, payload.expected_revision,
                name=payload.name, objective=payload.objective, bounds=payload.bounds,
                knowledge_ids=payload.knowledge_ids)

    def update_plan(self, graph_id: str, group_id: str, payload: UpdatePlan, request: Request):
        repo = self.repository(graph_id, request, write=True)
        self.require_group(repo, graph_id, group_id, request)
        with group_errors():
            return GroupMembership(repo).update_plan(group_id, payload)

    def update_leader(self, graph_id: str, group_id: str, payload: UpdateLeader, request: Request):
        repo = self.repository(graph_id, request, write=True)
        self.require_group(repo, graph_id, group_id, request)
        self.core.node_ops.require_node_visible(payload.leader_id, graph_id, request)
        with group_errors():
            return GroupMembership(repo).set_leader(group_id, **payload.model_dump())

    def dissolve_group(self, graph_id: str, group_id: str, request: Request,
                       expected_revision: int = Query(ge=1)):
        repo = self.repository(graph_id, request, write=True)
        self.require_group(repo, graph_id, group_id, request)
        with group_errors():
            GroupMembership(repo).dissolve(group_id, expected_revision)
        return {"ok": True}

    def assign_member(self, graph_id: str, payload: AssignGroupMember, request: Request):
        repo = self.repository(graph_id, request, write=True)
        self.core.node_ops.require_node_visible(payload.member_id, graph_id, request)
        self.core.node_ops.require_node_visible(payload.target_id, graph_id, request)
        member_private = self.core.node_ops._node_is_private(graph_id, payload.member_id)
        target_private = self.core.node_ops._node_is_private(graph_id, payload.target_id)
        group_name = payload.group_name
        if not group_name:
            labels = self._member_display_labels(graph_id, type("_G", (), {"members": [type("_M", (), {"node_id": payload.target_id})()]})())
            group_name = labels.get(payload.target_id) or payload.target_id
        with group_errors():
            return GroupMembership(repo).assign_under(
                payload.member_id,
                payload.target_id,
                group_name=group_name,
                member_private=member_private,
                target_private=target_private,
            )

    def move_member(self, graph_id: str, node_id: str, payload: MoveMember, request: Request):
        repo = self.repository(graph_id, request, write=True)
        self.core.node_ops.require_node_visible(node_id, graph_id, request)
        for group_id in (payload.expected_source, payload.target_group_id):
            if group_id:
                self.require_group(repo, graph_id, group_id, request)
        private = self.core.node_ops._node_is_private(graph_id, node_id)
        with group_errors():
            group = GroupMembership(repo).move(node_id, payload.target_group_id,
                expected_source=payload.expected_source, role=payload.role, private=private,
                dissolve_if_singleton=payload.dissolve_if_singleton)
        return {"group": group}

    def update_member_role(self, graph_id: str, group_id: str, node_id: str,
                           payload: UpdateMemberRole, request: Request):
        repo = self.repository(graph_id, request, write=True)
        self.require_group(repo, graph_id, group_id, request)
        self.core.node_ops.require_node_visible(node_id, graph_id, request)
        with group_errors():
            return GroupMembership(repo).update_role(group_id, node_id, **payload.model_dump())

    def list_events(self, graph_id: str, group_id: str, request: Request,
                    after: int = Query(default=0, ge=0), limit: int = Query(default=100, ge=1, le=500),
                    latest: bool = False, before: int = Query(default=0, ge=0)):
        repo = self.repository(graph_id, request)
        self.require_group(repo, graph_id, group_id, request)
        with group_errors():
            return repo.events(group_id, after=after, limit=limit, latest=latest, before=before)

    def _member_display_labels(self, graph_id: str, group) -> dict[str, str]:
        graph_dir = Path(self.core.graph_runtime._graph_dir(graph_id))
        labels: dict[str, str] = {}
        for member in group.members:
            config_path = graph_dir / member.node_id / "config.json"
            if not config_path.is_file():
                continue
            try:
                config = node_config_service.read_persistent_strict(config_path)
            except NodeConfigNotFoundError:
                continue
            except NodeConfigReadError as exc:
                raise HTTPException(500, str(exc)) from exc
            display_name = str(config.get("DisplayName") or "").strip()
            if display_name:
                labels[member.node_id] = display_name
        return labels

    def send_message(self, graph_id: str, group_id: str, payload: PublishMessage, request: Request):
        repo = self.repository(graph_id, request, write=True)
        group = self.require_group(repo, graph_id, group_id, request)
        member_labels = None
        if (payload.intent == "action" and payload.recipient_id is None
                and payload.recipient_ids is None and not payload.broadcast_reason.strip()
                and ("@" in payload.text or "＠" in payload.text)):
            member_labels = self._member_display_labels(graph_id, group)
        with group_errors():
            return GroupMessages(repo).publish(group_id, payload, None, member_labels=member_labels)

    def delivery_status(self, graph_id: str, group_id: str, request: Request):
        repo = self.repository(graph_id, request)
        self.require_group(repo, graph_id, group_id, request)
        with group_errors():
            return {"deliveries": GroupDelivery(repo).status(group_id)}

    def create_task(self, graph_id: str, group_id: str, payload: CreateTask, request: Request):
        repo = self.repository(graph_id, request, write=True)
        self.require_group(repo, graph_id, group_id, request)
        with group_errors():
            return GroupTasks(repo).create(group_id, payload, None)

    def update_task(self, graph_id: str, group_id: str, task_id: str, payload: UpdateTask, request: Request):
        repo = self.repository(graph_id, request, write=True)
        self.require_group(repo, graph_id, group_id, request)
        with group_errors():
            return GroupTasks(repo).update(group_id, task_id, payload, None)


def register_group_routes(app, core):
    api = GroupApi(core)
    router = APIRouter(prefix="/api/graphs/{graph_id}", tags=["groups"])
    router.add_api_route("/groups", api.list_groups, methods=["GET"])
    router.add_api_route("/groups", api.create_group, methods=["POST"])
    router.add_api_route("/groups/assign", api.assign_member, methods=["POST"])
    router.add_api_route("/group-chats", api.list_chats, methods=["GET"])
    router.add_api_route("/group-chats", api.create_chat, methods=["POST"])
    router.add_api_route("/groups/{group_id}", api.get_group, methods=["GET"])
    router.add_api_route("/groups/{group_id}", api.update_group, methods=["PATCH"])
    router.add_api_route("/groups/{group_id}/plan", api.update_plan, methods=["PATCH"])
    router.add_api_route("/groups/{group_id}/leader", api.update_leader, methods=["PATCH"])
    router.add_api_route("/groups/{group_id}", api.dissolve_group, methods=["DELETE"])
    router.add_api_route("/group-members/{node_id}", api.move_member, methods=["PUT"])
    router.add_api_route("/groups/{group_id}/members/{node_id}", api.update_member_role, methods=["PATCH"])
    router.add_api_route("/groups/{group_id}/events", api.list_events, methods=["GET"])
    router.add_api_route("/groups/{group_id}/messages", api.send_message, methods=["POST"])
    router.add_api_route("/groups/{group_id}/deliveries", api.delivery_status, methods=["GET"])
    router.add_api_route("/groups/{group_id}/tasks", api.create_task, methods=["POST"])
    router.add_api_route("/groups/{group_id}/tasks/{task_id}", api.update_task, methods=["PATCH"])
    app.include_router(router)
