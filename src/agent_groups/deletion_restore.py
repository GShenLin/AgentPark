"""Restore a deleted member without overwriting work done by peers meanwhile."""
from contextlib import contextmanager
from pathlib import Path

from .contracts import Contract, GroupConflict, GroupMember, GroupTask, Identifier
from .repository import GroupRepository, timestamp


class DeletedChatMember(Contract):
    group_id: Identifier
    member: GroupMember


class DeletedMember(DeletedChatMember):
    tasks: list[GroupTask]


@contextmanager
def restore_deleted_member(graph_directory: str, snapshot: dict | None):
    if snapshot is None:
        yield
        return
    board_fields = {key: value for key, value in snapshot.items() if key != "chats"}
    board_member = DeletedMember.model_validate(board_fields) if board_fields else None
    chat_members = [DeletedChatMember.model_validate(chat) for chat in snapshot.get("chats", [])]
    directory = Path(graph_directory)
    if not (directory / "groups.sqlite3").is_file():
        raise GroupConflict("original group store no longer exists")
    repo = GroupRepository(directory)
    with repo.transaction() as db:
        if board_member is not None:
            restore_board_member(repo, db, board_member)
        for saved in chat_members:
            group = repo.read(db, saved.group_id)
            if group.kind != "chat" or any(m.node_id == saved.member.node_id for m in group.members):
                raise GroupConflict("restored node identity already belongs to this chat")
            group.members.append(saved.member)
            repo.save(db, group)
            repo.event(db, group, "member_restored", None,
                       {"member": saved.member.model_dump(), "restored_task_ids": []}, recipients=[])
        yield


def restore_board_member(repo, db, saved: DeletedMember):
    group = repo.read(db, saved.group_id)
    if group.kind != "board" or db.execute("SELECT 1 FROM members WHERE node_id=?", (saved.member.node_id,)).fetchone():
        raise GroupConflict("restored node identity already belongs to a group")
    tasks = {task.id: task for task in group.tasks}
    for original in saved.tasks:
        current = tasks.get(original.id)
        if (current is None or current.revision != original.revision + 1
                or current.owner_id is not None or current.status != "blocked"):
            raise GroupConflict("released task changed after deletion; undo would overwrite newer work")
    group.members.append(saved.member)
    if group.leader_id is None:
        group.leader_id = saved.member.node_id
    for original in saved.tasks:
        restored = original.model_copy(update={"revision": tasks[original.id].revision + 1,
                                               "updated_at": timestamp()})
        group.tasks[group.tasks.index(tasks[original.id])] = restored
    db.execute("INSERT INTO members VALUES(?,?)", (saved.member.node_id, group.id))
    repo.save(db, group)
    repo.event(db, group, "member_restored", None,
               {"member": saved.member.model_dump(), "restored_task_ids": [t.id for t in saved.tasks]}, recipients=[])
