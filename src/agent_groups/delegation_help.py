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
    leader_id: Identifier | None = None
    pause_for_reply: bool = True
    artifacts: list[str] = Field(default_factory=list, max_length=50)


def _record_help_in_tx(
    repo: GroupRepository,
    db,
    groups_by_id: dict[str, AgentGroup],
    member_id: str,
    command: AskGroupLeader,
    *,
    member_session_id: str = "",
    active_dispatch_id: str = "",
) -> tuple[AgentGroup, GroupTaskDispatch | None, GroupHelpRequest]:
    target_id = command.task_id or active_dispatch_id or None
    dispatch: GroupTaskDispatch | None = None
    group: AgentGroup | None = None

    if target_id:
        dispatch = repo.read_dispatch(db, target_id)
        if dispatch.group_id not in groups_by_id:
            raise GroupNotFound("group task dispatch not found")
        group = groups_by_id[dispatch.group_id]
        if not group.leader_id:
            raise GroupConflict("group has no leader configured")
        if group.leader_id == member_id:
            raise GroupPermissionError("group leader cannot ask themselves for help")
        if command.leader_id and group.leader_id != command.leader_id:
            raise GroupConflict("specified leader_id does not match the task's group leader")
        if dispatch.member_node_id != member_id:
            raise GroupPermissionError("only the assigned member can request help for this task")
        if dispatch.status not in ("queued", "running"):
            raise GroupConflict(f"cannot request mid-task help on a {dispatch.status} task")
    else:
        eligible = list(groups_by_id.values())
        if command.leader_id:
            eligible = [item for item in eligible if item.leader_id == command.leader_id]
            if not eligible:
                raise GroupPermissionError("specified leader is not a superior leader of this node")
        eligible_ids = [item.id for item in eligible]
        placeholders = ",".join("?" for _ in eligible_ids)
        rows = db.execute(
            f"""SELECT document FROM group_dispatches
                WHERE group_id IN ({placeholders}) AND member_node_id=? AND status IN ('running','queued')
                ORDER BY created_at DESC""",
            (*eligible_ids, member_id),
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
            group = groups_by_id[dispatch.group_id]
        elif len(eligible) == 1:
            group = eligible[0]
        else:
            if member_session_id:
                session_row = db.execute(
                    f"""SELECT document FROM group_dispatches
                        WHERE group_id IN ({placeholders}) AND member_node_id=? AND member_session_id=?
                        ORDER BY created_at DESC LIMIT 1""",
                    (*eligible_ids, member_id, member_session_id),
                ).fetchone()
                if session_row is not None:
                    session_dispatch = GroupTaskDispatch.model_validate_json(session_row["document"])
                    group = groups_by_id[session_dispatch.group_id]
            if group is None:
                raise GroupConflict(
                    "you belong to multiple groups; specify task_id or leader_id to choose which leader to ask"
                )
        if not group.leader_id:
            raise GroupConflict("group has no leader configured")
        if group.leader_id == member_id:
            raise GroupPermissionError("group leader cannot ask themselves for help")

    now = timestamp()
    artifacts = [item.strip() for item in command.artifacts if isinstance(item, str) and item.strip()]
    resolved_member_session = str(member_session_id or (dispatch.member_session_id if dispatch is not None else "") or "").strip()[:160]
    help_request = GroupHelpRequest(
        id=uuid.uuid4().hex,
        message=command.message,
        artifacts=artifacts,
        pause_for_reply=command.pause_for_reply,
        created_at=now,
        member_session_id=resolved_member_session,
    )
    if dispatch is not None:
        dispatch.status = "running"
        dispatch.started_at = dispatch.started_at or now
        if member_session_id and not dispatch.member_session_id:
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
        return _record_help_in_tx(
            repo,
            db,
            {group.id: group},
            member_id,
            command,
            member_session_id=member_session_id,
            active_dispatch_id=active_dispatch_id,
        )


def record_node_help_request(
    repo: GroupRepository,
    member_id: str,
    command: AskGroupLeader,
    *,
    member_session_id: str = "",
    active_dispatch_id: str = "",
) -> tuple[AgentGroup, GroupTaskDispatch | None, GroupHelpRequest]:
    """Record a mid-task help request across all groups where member_id is a subordinate member."""
    with repo.transaction() as db:
        rows = db.execute(
            """SELECT m.group_id, m.role
               FROM members m
               JOIN groups g ON g.id = m.group_id
               WHERE m.node_id = ?
               ORDER BY g.rowid""",
            (member_id,),
        ).fetchall()
        if not rows:
            raise GroupNotFound("current node does not belong to any collaboration group")
        parent_groups: dict[str, AgentGroup] = {}
        for row in rows:
            if row["role"] == "member":
                grp = repo.read(db, row["group_id"], member_id)
                parent_groups[grp.id] = grp
        if not parent_groups:
            raise GroupPermissionError("group leader cannot ask themselves for help")
        return _record_help_in_tx(
            repo,
            db,
            parent_groups,
            member_id,
            command,
            member_session_id=member_session_id,
            active_dispatch_id=active_dispatch_id,
        )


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
            if not item.waiting_for_leader:
                continue
            unreplied_sessions = {
                req.member_session_id for req in item.help_requests if not req.replied_at and req.member_session_id
            }
            if item.member_session_id == member_session_id or member_session_id in unreplied_sessions:
                target = item
                break
        if target is None:
            return None
        now = timestamp()
        reply_session_id = str(leader_session_id or "default").strip() or "default"
        target.waiting_for_leader = False
        target.updated_at = now
        for req in reversed(target.help_requests):
            if not req.replied_at:
                req.leader_reply = reply_prompt[:32000]
                req.reply_session_id = reply_session_id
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
                "reply_session_id": reply_session_id,
            },
            recipients=[],
        )
        return target


def record_help_callback_session(
    repo: GroupRepository,
    dispatch_id: str,
    help_id: str,
    callback_session_id: str,
) -> GroupTaskDispatch | None:
    """Persist the fresh leader session ID allocated for a mid-task help request."""
    clean_session = str(callback_session_id or "").strip()[:160]
    if not dispatch_id or not clean_session:
        return None
    with repo.transaction() as db:
        try:
            dispatch = repo.read_dispatch(db, dispatch_id)
        except GroupNotFound:
            return None
        dispatch.last_callback_session_id = clean_session
        for req in reversed(dispatch.help_requests):
            if req.id == help_id:
                req.callback_session_id = clean_session
                break
        dispatch.updated_at = timestamp()
        return repo.save_dispatch(db, dispatch)
