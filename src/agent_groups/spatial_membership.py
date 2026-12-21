"""Atomic frame membership reconciliation, independent of canvas/file storage."""
from dataclasses import dataclass

from .contracts import AgentGroup, GroupBounds, GroupConflict, GroupMember
from .node_lifecycle import detach_member


@dataclass(frozen=True)
class SpatialMember:
    node_id: str
    x: float
    y: float
    private: bool = False


def covered(bounds: GroupBounds, node: SpatialMember) -> bool:
    return (bounds.x <= node.x < bounds.x + bounds.width
            and bounds.y <= node.y < bounds.y + bounds.height)


def reconcile(repo, db, group: AgentGroup, bounds: GroupBounds, nodes: list[SpatialMember]):
    for row in db.execute("SELECT document FROM groups"):
        other = AgentGroup.model_validate_json(row[0])
        b = other.bounds
        if not other.dissolved and other.id != group.id and b is not None and (
            bounds.x < b.x + b.width and bounds.x + bounds.width > b.x
            and bounds.y < b.y + b.height and bounds.y + bounds.height > b.y
        ):
            raise GroupConflict("组范围不能与其他组重叠；请调整边框后重试。")
    members = {node.node_id: node for node in nodes if covered(bounds, node)}
    existing = {member.node_id for member in group.members}
    for node_id in members:
        if node_id in existing:
            continue
        rows = db.execute("SELECT group_id, role FROM members WHERE node_id=?", (node_id,)).fetchall()
        for row in rows:
            other = repo.read(db, row["group_id"])
            if other.bounds is not None and other.id != group.id:
                raise GroupConflict("范围内的 Agent 已属于其他组，请先调整其成员关系。")
            if row["role"] == "member" and other.id != group.id:
                raise GroupConflict("范围内的 Agent 已隶属其他上级分组，请先调整其成员关系。")
        if group.leader_id is not None and (
            group.leader_id == node_id or group.leader_id in repo.descendant_ids(db, node_id)
        ):
            raise GroupConflict("调整边框会形成循环嵌套分组，请先调整成员关系。")
    for member in list(group.members):
        if member.node_id not in members:
            detach_member(repo, db, group, member.node_id, reason="frame_resized")
    existing = {member.node_id for member in group.members}
    for node_id, node in members.items():
        if node_id not in existing:
            member = GroupMember(node_id=node_id)
            group.members.append(member)
            leads_other = db.execute(
                "SELECT 1 FROM members WHERE node_id=? AND role='leader'",
                (node_id,),
            ).fetchone() is not None
            role = "leader" if (group.leader_id is None and not leads_other) else "member"
            if role == "leader":
                group.leader_id = node_id
            group.private = group.private or node.private
            db.execute("INSERT INTO members(node_id, group_id, role) VALUES(?,?,?)", (node_id, group.id, role))
            repo.save(db, group)
            repo.event(db, group, "member_joined", None, {"member": member.model_dump()}, recipients=[])
