"""Simplified leader/member group inspection, task dispatch, and result reporting."""
from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any, Callable, Literal

from pydantic import Field

from src.node_storage.graph_config_file import read_graph_config
from src.node_storage.node_config_service import read_node_config_optional
from src.node_storage.node_session_store import SESSION_NODE_TYPES, list_sessions
from src.node_storage.node_state_machine import parse_node_state
from src.web_backend.node_notes import normalize_node_notes

from .contracts import (
    Contract,
    DispatchStatus,
    GroupConflict,
    GroupNotFound,
    GroupPermissionError,
    GroupTaskDispatch,
    Identifier,
    Text,
    Title,
)
from .delegation_help import AskGroupLeader, record_help_request, resume_waiting_dispatch
from .repository import GroupRepository, timestamp

_SENSITIVE_KEY_FRAGMENTS = ("token", "secret", "password", "api_key", "apikey", "cookie", "credential", "private_key")
_EXCLUDED_CONFIG_KEYS = frozenset({
    "pending", "inflight", "completed_requests", "last_completed_request",
    "runtime_tool_calls", "last_runtime_event", "held_outputs", "ui",
    "last_message", "last_output", "node_event_seq", "graph_id", "node_id",
    "DisplayName", "tools", "skills", "mcp_servers", "plugins", "state",
})


class DispatchGroupTask(Contract):
    member_id: Identifier
    title: Title
    prompt: Text
    member_session_id: Identifier | None = Field(
        default=None,
        description="Optional existing session_id on the member node to continue/follow up in; omit to start a fresh task session.",
    )


class ListGroupTasks(Contract):
    task_id: Identifier | None = None
    member_id: Identifier | None = None
    status: DispatchStatus | None = None
    limit: int = Field(default=20, ge=1, le=50)


class ReportGroupTaskResult(Contract):
    task_id: Identifier | None = None
    status: Literal["completed", "failed"] = "completed"
    summary: Text
    artifacts: list[str] = Field(default_factory=list, max_length=50)


def _string_list(value: object) -> list[str]:
    if not isinstance(value, list):
        return []
    result: list[str] = []
    seen: set[str] = set()
    for item in value:
        if not isinstance(item, str):
            continue
        text = item.strip()
        if text and text not in seen:
            seen.add(text)
            result.append(text)
    return result


def _sanitize_node_config(raw: dict[str, Any]) -> dict[str, Any]:
    cleaned: dict[str, Any] = {}
    for key, value in raw.items():
        if not isinstance(key, str) or not key or key.startswith("_") or key in _EXCLUDED_CONFIG_KEYS:
            continue
        lowered = key.lower()
        if any(fragment in lowered for fragment in _SENSITIVE_KEY_FRAGMENTS):
            continue
        if isinstance(value, str) and len(value) > 4000:
            cleaned[key] = value[:4000] + "...(truncated)"
        else:
            cleaned[key] = value
    return cleaned


def _recent_member_sessions(config_path: Path, type_id: str, *, limit: int = 8) -> list[dict[str, str]]:
    if type_id not in SESSION_NODE_TYPES or not config_path.is_file():
        return []
    try:
        rows = list_sessions(str(config_path))
    except Exception:
        return []
    active = [
        row for row in rows
        if isinstance(row, dict)
        and not row.get("archived")
        and not row.get("deleted")
        and not row.get("group_chat_id")
    ]
    active.sort(key=lambda row: str(row.get("created_at") or ""), reverse=True)
    return [
        {
            "session_id": str(row.get("id") or ""),
            "title": str(row.get("title") or ""),
            "created_at": str(row.get("created_at") or ""),
        }
        for row in active[:limit]
        if str(row.get("id") or "")
    ]


def _read_graph_notes(graph_dir: Path) -> dict[str, str]:
    graph_config_path = graph_dir / "graph.json"
    if not graph_config_path.is_file():
        return {}
    try:
        return normalize_node_notes(read_graph_config(str(graph_config_path)).get("node_notes"))
    except Exception:
        return {}


def inspect_group_members(
    graph_dir: Path,
    repo: GroupRepository,
    group_id: str,
    actor_id: str,
    *,
    actor_session_id: str = "default",
) -> dict[str, Any]:
    group = repo.get(group_id, actor_id)
    notes = _read_graph_notes(graph_dir)
    active_counts: dict[str, int] = {}
    for dispatch in repo.list_dispatches(group.id, limit=100):
        if dispatch.status in ("queued", "running"):
            active_counts[dispatch.member_node_id] = active_counts.get(dispatch.member_node_id, 0) + 1
    members_payload: list[dict[str, Any]] = []
    for member in group.members:
        config_path = graph_dir / member.node_id / "config.json"
        raw_cfg = read_node_config_optional(str(config_path)) if config_path.is_file() else {}
        if not isinstance(raw_cfg, dict):
            raw_cfg = {}
        pending = raw_cfg.get("pending")
        type_id = str(raw_cfg.get("type_id") or "")
        members_payload.append({
            "node_id": member.node_id,
            "name": str(raw_cfg.get("DisplayName") or member.node_id),
            "type_id": type_id,
            "is_leader": member.node_id == group.leader_id,
            "is_self": member.node_id == actor_id,
            "note": notes.get(member.node_id, ""),
            "role": member.role,
            "state": parse_node_state(raw_cfg.get("state")),
            "pending_count": len(pending) if isinstance(pending, list) else 0,
            "active_task_count": active_counts.get(member.node_id, 0),
            "supports_sessions": type_id in SESSION_NODE_TYPES,
            "recent_sessions": _recent_member_sessions(config_path, type_id),
            "tools": _string_list(raw_cfg.get("tools")),
            "skills": _string_list(raw_cfg.get("skills")),
            "mcp_servers": _string_list(raw_cfg.get("mcp_servers")),
            "plugins": _string_list(raw_cfg.get("plugins")),
            "config": _sanitize_node_config(raw_cfg),
        })
    members_payload.sort(key=lambda item: (not item["is_leader"], item["node_id"]))
    return {
        "group_id": group.id,
        "group_name": group.name,
        "leader_id": group.leader_id,
        "is_leader": group.leader_id == actor_id,
        "your_node_id": actor_id,
        "your_session_id": actor_session_id or "default",
        "members": members_payload,
    }


class GroupDelegation:
    """Domain operations for leader task dispatch, progress inspection, and member feedback."""

    def __init__(self, graph_dir: Path, repository: GroupRepository):
        self.graph_dir = graph_dir
        self.repo = repository

    def list_group(self, group_id: str, actor_id: str, *, session_id: str = "default") -> dict[str, Any]:
        return inspect_group_members(self.graph_dir, self.repo, group_id, actor_id, actor_session_id=session_id)

    def create_dispatch(
        self,
        group_id: str,
        leader_id: str,
        leader_session_id: str,
        command: DispatchGroupTask,
        *,
        access_role: Literal["developer", "nondeveloper"] = "developer",
    ) -> GroupTaskDispatch:
        now = timestamp()
        with self.repo.transaction() as db:
            group = self.repo.read(db, group_id, leader_id)
            if group.kind != "board":
                raise GroupConflict("group task dispatch requires a collaboration group")
            if group.leader_id != leader_id:
                raise GroupPermissionError("only the group leader can dispatch tasks to members")
            if command.member_id == leader_id:
                raise GroupConflict("cannot dispatch a group task to yourself")
            if command.member_id not in {member.node_id for member in group.members}:
                raise GroupPermissionError("target member is not in your group")
            dispatch = GroupTaskDispatch(
                id=uuid.uuid4().hex,
                group_id=group.id,
                leader_node_id=leader_id,
                leader_session_id=str(leader_session_id or "default").strip() or "default",
                member_node_id=command.member_id,
                title=command.title,
                prompt=command.prompt,
                status="queued",
                access_role=access_role,
                created_at=now,
                updated_at=now,
            )
            self.repo.save_dispatch(db, dispatch)
            self.repo.event(
                db, group, "group_task_dispatched", leader_id,
                {"dispatch_id": dispatch.id, "member_node_id": dispatch.member_node_id,
                 "leader_session_id": dispatch.leader_session_id, "title": dispatch.title},
                recipients=[],
            )
            return dispatch

    def bind_member_session(self, dispatch_id: str, member_session_id: str) -> GroupTaskDispatch:
        with self.repo.transaction() as db:
            dispatch = self.repo.read_dispatch(db, dispatch_id)
            dispatch.member_session_id = str(member_session_id or "default").strip() or "default"
            dispatch.updated_at = timestamp()
            return self.repo.save_dispatch(db, dispatch)

    def mark_running(self, dispatch_id: str, member_id: str, *, member_session_id: str = "") -> GroupTaskDispatch | None:
        with self.repo.transaction() as db:
            try:
                dispatch = self.repo.read_dispatch(db, dispatch_id)
            except GroupNotFound:
                return None
            if dispatch.member_node_id != member_id or dispatch.status in ("completed", "failed", "cancelled"):
                return dispatch
            now = timestamp()
            dispatch.status = "running"
            dispatch.started_at = dispatch.started_at or now
            if member_session_id:
                dispatch.member_session_id = member_session_id
            dispatch.updated_at = now
            return self.repo.save_dispatch(db, dispatch)

    def list_tasks(
        self,
        group_id: str,
        actor_id: str,
        command: ListGroupTasks,
        *,
        live_progress_reader: Callable[[str, str], dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        group = self.repo.get(group_id, actor_id)
        is_leader = group.leader_id == actor_id
        if not is_leader and command.member_id and command.member_id != actor_id:
            raise GroupPermissionError("only the group leader can inspect other members' tasks")
        if command.task_id is not None:
            with self.repo.connect() as db:
                dispatch = self.repo.read_dispatch(db, command.task_id)
            if dispatch.group_id != group.id:
                raise GroupNotFound("group task dispatch not found")
            if not is_leader and dispatch.member_node_id != actor_id:
                raise GroupPermissionError("only the group leader can inspect other members' tasks")
            items = [dispatch]
        else:
            effective_member = command.member_id if is_leader else actor_id
            items = self.repo.list_dispatches(
                group.id, member_id=effective_member, status=command.status, limit=command.limit,
            )
        enriched = []
        for item in items:
            entry = item.model_dump()
            if item.status in ("queued", "running") and live_progress_reader is not None:
                entry["live"] = live_progress_reader(item.member_node_id, item.member_session_id or "default")
            enriched.append(entry)
        return {"group_id": group.id, "leader_id": group.leader_id, "tasks": enriched, "count": len(enriched)}

    def record_result(
        self,
        group_id: str,
        member_id: str,
        command: ReportGroupTaskResult,
        *,
        member_session_id: str = "",
        active_dispatch_id: str = "",
        reported_by_tool: bool = True,
        error: str = "",
    ) -> tuple[GroupTaskDispatch, bool]:
        """Record a task result; returns (dispatch, should_deliver_feedback)."""
        with self.repo.transaction() as db:
            group = self.repo.read(db, group_id, member_id)
            target_id = command.task_id or active_dispatch_id or None
            if target_id:
                dispatch = self.repo.read_dispatch(db, target_id)
                if dispatch.group_id != group.id:
                    raise GroupNotFound("group task dispatch not found")
            else:
                rows = db.execute(
                    """SELECT document FROM group_dispatches
                       WHERE group_id=? AND member_node_id=? AND status IN ('running','queued')
                       ORDER BY created_at DESC""",
                    (group.id, member_id),
                ).fetchall()
                candidates = [GroupTaskDispatch.model_validate_json(row["document"]) for row in rows]
                if member_session_id:
                    matched = [item for item in candidates if item.member_session_id == member_session_id]
                    if matched:
                        candidates = matched
                if not candidates:
                    raise GroupNotFound("no active group task found for this member")
                if len(candidates) > 1:
                    raise GroupConflict("multiple active group tasks found; specify task_id explicitly")
                dispatch = candidates[0]
            if dispatch.member_node_id != member_id:
                raise GroupPermissionError("only the assigned member can report this task's result")
            if not reported_by_tool and not error and dispatch.waiting_for_leader and dispatch.status in ("queued", "running"):
                return dispatch, False
            if not reported_by_tool and dispatch.reported_by_tool and dispatch.feedback_delivered:
                return dispatch, False
            now = timestamp()
            dispatch.status = command.status
            dispatch.waiting_for_leader = False
            dispatch.result_summary = command.summary
            dispatch.artifacts = [item.strip() for item in command.artifacts if isinstance(item, str) and item.strip()]
            if error:
                dispatch.error = error[:8000]
            elif command.status == "failed" and not dispatch.error:
                dispatch.error = command.summary[:8000]
            if reported_by_tool:
                dispatch.reported_by_tool = True
            dispatch.completed_at = dispatch.completed_at or now
            dispatch.updated_at = now
            self.repo.save_dispatch(db, dispatch)
            should_deliver = not dispatch.feedback_delivered
            self.repo.event(
                db, group, "group_task_reported", member_id,
                {"dispatch_id": dispatch.id, "status": dispatch.status, "title": dispatch.title,
                 "leader_node_id": dispatch.leader_node_id, "leader_session_id": dispatch.leader_session_id},
                recipients=[],
            )
            return dispatch, should_deliver

    def mark_feedback_status(self, dispatch_id: str, *, delivered: bool, error: str = "") -> GroupTaskDispatch | None:
        with self.repo.transaction() as db:
            try:
                dispatch = self.repo.read_dispatch(db, dispatch_id)
            except GroupNotFound:
                return None
            dispatch.feedback_delivered = delivered
            dispatch.feedback_error = error[:8000] if error else ""
            dispatch.updated_at = timestamp()
            return self.repo.save_dispatch(db, dispatch)

    def record_help_request(self, group_id: str, member_id: str, command: AskGroupLeader, *,
                            member_session_id: str = "", active_dispatch_id: str = ""):
        return record_help_request(
            self.repo, group_id, member_id, command,
            member_session_id=member_session_id, active_dispatch_id=active_dispatch_id,
        )

    def resume_waiting_dispatch(self, group_id: str, leader_id: str, leader_session_id: str,
                                member_id: str, member_session_id: str, reply_prompt: str):
        return resume_waiting_dispatch(
            self.repo, group_id, leader_id, leader_session_id, member_id, member_session_id, reply_prompt,
        )
