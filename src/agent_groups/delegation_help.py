"""Mid-task member-to-leader help requests and leader resume helpers."""
from __future__ import annotations

import uuid
from pydantic import Field

from .contracts import (
    AgentGroup,
    Contract,
    GroupConflict,
    GroupHelpRequest,
    GroupNotFound,
    GroupPermissionError,
    GroupTaskDispatch,
    Identifier,
    Text,
)
from .repository import GroupRepository, timestamp


class AskGroupLeader(Contract):
    message: Text
    task_id: Identifier | None = None
    pause_for_reply: bool = True
    artifacts: list[str] = Field(default_factory=list, max_length=50)


def record_help_request(
    repo: GroupRepository,
    group_id: str,
    member_id: str,
    command: AskGroupLeader,
    *,
    member_session_id: str = "",
    active_dispatch_id: str = "",
) -> tuple[AgentGroup, GroupTaskDispatch | None, GroupHelpRequest]:
    """Record a mid-task help request from a group member without closing the active task."""
    with repo.transaction() as db:
        group = repo.read(db, group_id, member_id)
        if not group.leader_id:
            raise GroupConflict("group has no leader configured")
        if group.leader_id == member_id:
            raise GroupPermissionError("group leader cannot ask themselves for help")
        target_id = command.task_id or active_dispatch_id or None
        dispatch: GroupTaskDispatch | None = None
        if target_id:
            dispatch = repo.read_dispatch(db, target_id)
            if dispatch.group_id != group.id:
                raise GroupNotFound("group task dispatch not found")
            if dispatch.member_node_id != member_id:
                raise GroupPermissionError("only the assigned member can request help for this task")
            if dispatch.status not in ("queued", "running"):
                raise GroupConflict(f"cannot request mid-task help on a {dispatch.status} task")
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
            if len(candidates) > 1:
                raise GroupConflict("multiple active group tasks found; specify task_id explicitly")
            if len(candidates) == 1:
                dispatch = candidates[0]

        now = timestamp()
        artifacts = [item.strip() for item in command.artifacts if isinstance(item, str) and item.strip()]
        help_request = GroupHelpRequest(
            id=uuid.uuid4().hex,
            message=command.message,
            artifacts=artifacts,
            pause_for_reply=command.pause_for_reply,
            created_at=now,
        )
        if dispatch is not None:
            dispatch.status = "running"
            dispatch.started_at = dispatch.started_at or now
            if member_session_id:
                dispatch.member_session_id = member_session_id
            if command.pause_for_reply:
                dispatch.waiting_for_leader = True
            dispatch.help_requests = [*dispatch.help_requests[-49:], help_request]
            dispatch.updated_at = now
            repo.save_dispatch(db, dispatch)

        repo.event(
            db,
            group,
            "group_member_help",
            member_id,
            {
                "help_id": help_request.id,
                "dispatch_id": dispatch.id if dispatch is not None else "",
                "leader_node_id": group.leader_id,
                "leader_session_id": (dispatch.leader_session_id if dispatch is not None else "default"),
                "member_session_id": member_session_id or (dispatch.member_session_id if dispatch is not None else "default"),
                "pause_for_reply": command.pause_for_reply,
            },
            recipients=[],
        )
        return group, dispatch, help_request


def resume_waiting_dispatch(
    repo: GroupRepository,
    group_id: str,
    leader_id: str,
    leader_session_id: str,
    member_id: str,
    member_session_id: str,
    reply_prompt: str,
) -> GroupTaskDispatch | None:
    """If the target member session has a running task waiting for leader help, resume it in-place."""
    if not member_session_id:
        return None
    with repo.transaction() as db:
        group = repo.read(db, group_id, leader_id)
        if group.leader_id != leader_id:
            raise GroupPermissionError("only the group leader can dispatch tasks")
        rows = db.execute(
            """SELECT document FROM group_dispatches
               WHERE group_id=? AND member_node_id=? AND status IN ('running','queued')
               ORDER BY created_at DESC""",
            (group.id, member_id),
        ).fetchall()
        target: GroupTaskDispatch | None = None
        for row in rows:
            item = GroupTaskDispatch.model_validate_json(row["document"])
            if item.member_session_id == member_session_id and item.waiting_for_leader:
                target = item
                break
        if target is None:
            return None
        now = timestamp()
        target.waiting_for_leader = False
        target.leader_session_id = str(leader_session_id or "default").strip() or "default"
        target.updated_at = now
        for req in reversed(target.help_requests):
            if not req.replied_at:
                req.leader_reply = reply_prompt[:32000]
                req.replied_at = now
                break
        repo.save_dispatch(db, target)
        repo.event(
            db,
            group,
            "group_task_resumed",
            leader_id,
            {
                "dispatch_id": target.id,
                "member_node_id": member_id,
                "member_session_id": member_session_id,
            },
            recipients=[],
        )
        return target
