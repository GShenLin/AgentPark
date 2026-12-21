"""Group state participates in node operations, rather than repairing it later."""
from contextlib import contextmanager
import json
from pathlib import Path

from .contracts import AgentGroup, GroupConflict, GroupTaskDispatch
from .repository import GroupRepository, timestamp


def detach_member(repo, db, group, node_id: str, *, reason: str = "left"):
    group.members = [member for member in group.members if member.node_id != node_id]
    if group.kind == "board":
        db.execute("DELETE FROM members WHERE node_id=? AND group_id=?", (node_id, group.id))
    if group.leader_id == node_id:
        next_leader = None
        for candidate in group.members:
            if group.kind != "board" or not db.execute(
                "SELECT 1 FROM members WHERE node_id=? AND role='leader' AND group_id!=?",
                (candidate.node_id, group.id),
            ).fetchone():
                next_leader = candidate.node_id
                break
        group.leader_id = next_leader
        if group.kind == "board" and next_leader is not None:
            db.execute(
                "UPDATE members SET role='leader' WHERE node_id=? AND group_id=?",
                (next_leader, group.id),
            )
    released = []
    for task in group.tasks:
        if task.owner_id == node_id and task.status != "done":
            task.owner_id = None
            task.status = "blocked"
            task.revision += 1
            task.updated_at = timestamp()
            released.append(task.model_dump())
    db.execute("""UPDATE deliveries SET state='cancelled' WHERE node_id=? AND state='pending'
        AND event_seq IN (SELECT seq FROM events WHERE group_id=?)""", (node_id, group.id))
    now = timestamp()
    for row in db.execute(
        "SELECT document FROM group_dispatches WHERE group_id=? AND member_node_id=? AND status IN ('queued','running')",
        (group.id, node_id),
    ).fetchall():
        dispatch = GroupTaskDispatch.model_validate_json(row["document"])
        dispatch.status = "cancelled"
        dispatch.error = f"member left group ({reason})"
        dispatch.updated_at = now
        dispatch.completed_at = now
        repo.save_dispatch(db, dispatch)
    repo.save(db, group)
    repo.event(db, group, "member_left", None,
               {"node_id": node_id, "reason": reason, "released_tasks": released,
                "leader_id": group.leader_id}, recipients=[])


@contextmanager
def node_departure(graph_directory: str, node_id: str, *, reason: str):
    """Commit membership/outbox only if the enclosing filesystem operation succeeds.

    Caller owns filesystem rollback, including a failure committing this context.
    Enter after cancelling active execution for deletion; moves require idle
    reservation. The database write lock prevents concurrent membership changes.
    Completed tasks retain historical author attribution.
    """
    directory = Path(graph_directory)
    if not (directory / "groups.sqlite3").is_file():
        yield
        return
    repo = GroupRepository(directory)
    with repo.transaction() as db:
        rows = db.execute(
            "SELECT group_id, role FROM members WHERE node_id=? ORDER BY CASE WHEN role='member' THEN 0 ELSE 1 END, group_id",
            (node_id,),
        ).fetchall()
        snapshot = None
        board_snapshots = []
        for row in rows:
            group = repo.read(db, row["group_id"])
            board_snapshots.append({
                "group_id": group.id,
                "member": next(m.model_dump() for m in group.members if m.node_id == node_id),
                "tasks": [t.model_dump() for t in group.tasks if t.owner_id == node_id and t.status != "done"],
                "was_leader": group.leader_id == node_id,
            })
            detach_member(repo, db, group, node_id, reason=reason)
        if board_snapshots:
            snapshot = {"board_groups": board_snapshots}
        chats = repo.member_chats(db, node_id)
        if chats:
            snapshot = {**(snapshot or {}), "chats": [
                {"group_id": chat.id, "member": next(m.model_dump() for m in chat.members if m.node_id == node_id)}
                for chat in chats
            ]}
            for chat in chats:
                detach_member(repo, db, chat, node_id, reason=reason)
        yield snapshot


def _rename_references(value, old: str, new: str):
    """Only identity fields change. Authored prose and request IDs are immutable."""
    if isinstance(value, list):
        return [_rename_references(item, old, new) for item in value]
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            if key in {"node_id", "owner_id", "actor_id", "recipient_id", "leader_id", "leader_node_id", "member_node_id"} and item == old:
                result[key] = new
            elif key == "recipient_ids" and isinstance(item, list):
                result[key] = [new if entry == old else entry for entry in item]
            else:
                result[key] = _rename_references(item, old, new)
        return result
    return value


@contextmanager
def node_rename(graph_directory: str, old: str, new: str):
    directory = Path(graph_directory)
    if old == new or not (directory / "groups.sqlite3").is_file():
        yield
        return
    repo = GroupRepository(directory)
    with repo.transaction() as db:
        # Combining two historical identities could expose old direct messages.
        if (db.execute("SELECT 1 FROM members WHERE node_id=?", (new,)).fetchone()
                or repo.member_chats(db, new)
                or db.execute("SELECT 1 FROM deliveries WHERE node_id=?", (new,)).fetchone()
                or db.execute("SELECT 1 FROM events WHERE actor_id=?", (new,)).fetchone()):
            raise GroupConflict("target name already identifies a member in group history")
        current_rows = db.execute("SELECT group_id FROM members WHERE node_id=?", (old,)).fetchall()
        current_ids = {chat.id for chat in repo.member_chats(db, old)}
        for row in current_rows:
            current_ids.add(row[0])
        changed_current = []
        for row in db.execute("SELECT id,document FROM groups").fetchall():
            before = json.loads(row["document"])
            after = _rename_references(before, old, new)
            if before != after:
                for previous, task in zip(before["tasks"], after["tasks"]):
                    if previous["owner_id"] != task["owner_id"]:
                        task["revision"] += 1
                        task["updated_at"] = timestamp()
                group = AgentGroup.model_validate(after)
                repo.save(db, group)
                if group.id in current_ids:
                    changed_current.append(group)
        db.execute("UPDATE members SET node_id=? WHERE node_id=?", (new, old))
        db.execute("UPDATE deliveries SET node_id=? WHERE node_id=?", (new, old))
        for row in db.execute("SELECT seq,actor_id,payload FROM events").fetchall():
            payload = json.loads(row["payload"])
            updated = _rename_references(payload, old, new)
            if "action_tasks" in updated and old in updated["action_tasks"]:
                updated["action_tasks"][new] = updated["action_tasks"].pop(old)
            if payload != updated or row["actor_id"] == old:
                db.execute("UPDATE events SET actor_id=?,payload=? WHERE seq=?",
                           (new if row["actor_id"] == old else row["actor_id"],
                            json.dumps(updated, ensure_ascii=False), row["seq"]))
        for row in db.execute("SELECT rowid,* FROM message_requests").fetchall():
            command = json.loads(row["command"])
            updated = _rename_references(command, old, new)
            if command != updated or row["actor_key"] == "node:" + old:
                from .contracts import PublishMessage
                excluded = set()
                if not updated.get("attachments"):
                    excluded.add("attachments")
                if updated.get("recipient_ids") is None:
                    excluded.add("recipient_ids")
                db.execute("UPDATE message_requests SET actor_key=?,command=? WHERE rowid=?",
                           ("node:" + new if row["actor_key"] == "node:" + old else row["actor_key"],
                            PublishMessage.model_validate(updated).model_dump_json(exclude=excluded), row["rowid"]))
        for row in db.execute("SELECT id,document FROM group_dispatches").fetchall():
            before = json.loads(row["document"])
            after = _rename_references(before, old, new)
            if before != after:
                dispatch = GroupTaskDispatch.model_validate(after)
                db.execute(
                    "UPDATE group_dispatches SET leader_node_id=?, member_node_id=?, document=? WHERE id=?",
                    (dispatch.leader_node_id, dispatch.member_node_id, dispatch.model_dump_json(), dispatch.id),
                )
        for group in changed_current:
            repo.event(db, group, "member_renamed", None, {"old_node_id": old, "node_id": new}, recipients=[])
        yield
