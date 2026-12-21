from __future__ import annotations

import uuid
from collections.abc import Callable

from .contracts import AgentGroup, CreateGroup, CreateGroupChat, GroupBounds, GroupConflict, GroupMember, UpdatePlan
from .repository import GroupRepository, timestamp
from .node_lifecycle import detach_member
from .spatial_membership import SpatialMember, reconcile


class GroupMembership:
    def __init__(self, repository: GroupRepository):
        self.repo = repository

    def create(self, command: CreateGroup | CreateGroupChat, *, private: bool = False,
               validate_members: Callable[[], bool] | None = None) -> AgentGroup:
        now = timestamp()
        board = isinstance(command, CreateGroup)
        group = AgentGroup(id=uuid.uuid4().hex, name=command.name, kind="board" if board else "chat",
                           objective=command.objective if board else "",
                           knowledge_ids=command.knowledge_ids if board else [],
                           bounds=command.bounds if board else None, members=command.members,
                           leader_id=(command.leader_id or command.members[0].node_id) if board else None,
                           private=private, created_at=now, updated_at=now)
        with self.repo.transaction() as db:
            if validate_members is not None:
                group.private = validate_members() or group.private
            if board:
                for member in group.members:
                    role = self.repo.member_role(group, member.node_id)
                    if db.execute("SELECT 1 FROM members WHERE node_id=? AND role=?", (member.node_id, role)).fetchone():
                        raise GroupConflict(f"node already belongs to a group: {member.node_id}")
                    if group.bounds is not None:
                        for row in db.execute("SELECT group_id FROM members WHERE node_id=?", (member.node_id,)).fetchall():
                            if self.repo.read(db, row[0]).bounds is not None:
                                raise GroupConflict(f"node already belongs to a group: {member.node_id}")
                if group.leader_id is not None:
                    for member in group.members:
                        if member.node_id != group.leader_id and group.leader_id in self.repo.descendant_ids(db, member.node_id):
                            raise GroupConflict("不能形成循环嵌套的分组关系。")
            self.repo.save(db, group, bump=False)
            if board:
                db.executemany(
                    "INSERT INTO members(node_id, group_id, role) VALUES(?,?,?)",
                    [(m.node_id, group.id, self.repo.member_role(group, m.node_id)) for m in group.members],
                )
            self.repo.event(db, group, "group_created", None, {"group": group.model_dump()}, recipients=[])
        return group

    def configure(self, group_id: str, expected_revision: int, *, name: str | None = None,
                  objective: str | None = None, bounds: GroupBounds | None = None,
                  knowledge_ids: list[str] | None = None,
                  layout: list[SpatialMember] | None = None) -> AgentGroup:
        if bounds is not None and layout is None:
            raise GroupConflict("resizing requires an authoritative node layout")
        with self.repo.transaction() as db:
            group = self.repo.read(db, group_id)
            if group.revision != expected_revision:
                raise GroupConflict("group changed; refresh before editing")
            if bounds is not None:
                if group.kind != "board":
                    raise GroupConflict("group chats have no board bounds")
                reconcile(self.repo, db, group, bounds, layout)
            changed = {}
            for key, value in (("name", name), ("objective", objective), ("bounds", bounds),
                               ("knowledge_ids", knowledge_ids)):
                if value is not None and getattr(group, key) != value:
                    changed[key] = value.model_dump() if key == "bounds" else value
            if not changed:
                return group
            group = AgentGroup.model_validate({**group.model_dump(), **changed})
            self.repo.save(db, group)
            # Frame changes update UI state, but must not wake agents to discuss geometry.
            self.repo.event(db, group, "group_updated", None, changed,
                            recipients=[])
            return group

    def update_plan(self, group_id: str, command: UpdatePlan) -> AgentGroup:
        """Compare the edited plan, independently of task or membership revisions."""
        with self.repo.transaction() as db:
            group = self.repo.read(db, group_id)
            if (group.name, group.objective) != (command.expected_name, command.expected_objective):
                raise GroupConflict("计划已被其他人修改；草稿已保留，请查看最新计划后再编辑。")
            changed = {key: getattr(command, key) for key in ("name", "objective")
                       if getattr(group, key) != getattr(command, key)}
            if changed:
                group = AgentGroup.model_validate({**group.model_dump(), **changed})
                self.repo.save(db, group)
                self.repo.event(db, group, "group_updated", None, changed,
                                recipients=[])
            return group

    def move(self, node_id: str, target_group_id: str | None, *, expected_source: str | None,
             role: str = "", private: bool = False, dissolve_if_singleton: bool = False) -> AgentGroup | None:
        member = GroupMember(node_id=node_id, role=role)
        with self.repo.transaction() as db:
            if expected_source is not None:
                source_row = db.execute(
                    "SELECT role FROM members WHERE node_id=? AND group_id=?",
                    (node_id, expected_source),
                ).fetchone()
                if source_row is None:
                    raise GroupConflict("membership changed; refresh before moving this node")
            elif target_group_id is None:
                if db.execute("SELECT 1 FROM members WHERE node_id=?", (node_id,)).fetchone():
                    raise GroupConflict("membership changed; refresh before moving this node")
                return None

            target = self.repo.read(db, target_group_id) if target_group_id else None
            if target is not None and target.kind != "board":
                raise GroupConflict("board membership cannot move into a group chat")
            if expected_source == target_group_id:
                return target

            target_role = "member"
            if target is not None:
                if db.execute("SELECT 1 FROM members WHERE node_id=? AND group_id=?", (node_id, target.id)).fetchone():
                    raise GroupConflict("membership changed; refresh before moving this node")
                if target.leader_id is None:
                    leads_other = db.execute(
                        "SELECT 1 FROM members WHERE node_id=? AND role='leader' AND (? IS NULL OR group_id!=?)",
                        (node_id, expected_source, expected_source),
                    ).fetchone() is not None
                    target_role = "member" if leads_other else "leader"
                else:
                    target_role = "member"
                if db.execute(
                    "SELECT 1 FROM members WHERE node_id=? AND role=? AND (? IS NULL OR group_id!=?)",
                    (node_id, target_role, expected_source, expected_source),
                ).fetchone():
                    raise GroupConflict("membership changed; refresh before moving this node")
                if target.bounds is not None:
                    for row in db.execute(
                        "SELECT group_id FROM members WHERE node_id=? AND (? IS NULL OR group_id!=?)",
                        (node_id, expected_source, expected_source),
                    ).fetchall():
                        if self.repo.read(db, row[0]).bounds is not None:
                            raise GroupConflict("membership changed; refresh before moving this node")
                if target_role == "member" and target.leader_id is not None:
                    if target.leader_id == node_id or target.leader_id in self.repo.descendant_ids(db, node_id):
                        raise GroupConflict("不能形成循环嵌套的分组关系。")

            if expected_source:
                source = self.repo.read(db, expected_source)
                detach_member(self.repo, db, source, node_id)
                if (dissolve_if_singleton or source.bounds is None) and (len(source.members) <= 1 or source.leader_id is None):
                    self._dissolve_in_tx(db, source)
            if target:
                # Membership removal must never publish previously private collaboration history.
                target.private = target.private or private
                target.members.append(member)
                if target_role == "leader":
                    target.leader_id = member.node_id
                db.execute(
                    "INSERT INTO members(node_id, group_id, role) VALUES(?,?,?)",
                    (node_id, target.id, target_role),
                )
                self.repo.save(db, target)
                self.repo.event(db, target, "member_joined", None, {"member": member.model_dump()}, recipients=[])
            return target

    def assign_under(
        self,
        member_id: str,
        target_id: str,
        *,
        group_name: str,
        member_private: bool = False,
        target_private: bool = False,
    ) -> AgentGroup:
        """Attach member_id directly under target_id, supporting multi-level nested groups."""
        if member_id == target_id:
            raise GroupConflict("cannot assign a node under itself")
        with self.repo.transaction() as db:
            if target_id in self.repo.descendant_ids(db, member_id):
                raise GroupConflict("不能将智能体挂在其下级成员下，避免形成循环嵌套。")
            source_row = db.execute(
                "SELECT group_id FROM members WHERE node_id=? AND role='member'",
                (member_id,),
            ).fetchone()
            target_row = db.execute(
                "SELECT group_id FROM members WHERE node_id=? AND role='leader'",
                (target_id,),
            ).fetchone()
            source_id = source_row[0] if source_row else None
            target_group_id = target_row[0] if target_row else None
            if source_id is not None and source_id == target_group_id:
                return self.repo.read(db, source_id)
            if source_id is not None:
                source = self.repo.read(db, source_id)
                detach_member(self.repo, db, source, member_id)
                if len(source.members) <= 1 or (source.bounds is None and source.leader_id is None):
                    self._dissolve_in_tx(db, source)
            if target_group_id is not None:
                target = self.repo.read(db, target_group_id)
                member = GroupMember(node_id=member_id)
                target.private = target.private or member_private
                target.members.append(member)
                if target.leader_id is None:
                    target.leader_id = target_id
                db.execute(
                    "INSERT INTO members(node_id, group_id, role) VALUES(?,?,?)",
                    (member_id, target.id, "member"),
                )
                self.repo.save(db, target)
                self.repo.event(db, target, "member_joined", None, {"member": member.model_dump()}, recipients=[])
                return target
            now = timestamp()
            group = AgentGroup(
                id=uuid.uuid4().hex,
                name=group_name.strip() or target_id,
                kind="board",
                bounds=None,
                members=[GroupMember(node_id=target_id), GroupMember(node_id=member_id)],
                leader_id=target_id,
                private=member_private or target_private,
                created_at=now,
                updated_at=now,
            )
            self.repo.save(db, group, bump=False)
            db.executemany(
                "INSERT INTO members(node_id, group_id, role) VALUES(?,?,?)",
                [(target_id, group.id, "leader"), (member_id, group.id, "member")],
            )
            self.repo.event(db, group, "group_created", None, {"group": group.model_dump()}, recipients=[])
            return group

    def _dissolve_in_tx(self, db, group: AgentGroup) -> AgentGroup:
        group.dissolved = True
        self.repo.save(db, group)
        db.execute("DELETE FROM members WHERE group_id=?", (group.id,))
        db.execute("""UPDATE deliveries SET state='cancelled' WHERE state='pending'
            AND event_seq IN (SELECT seq FROM events WHERE group_id=?)""", (group.id,))
        now = timestamp()
        for row in db.execute(
            "SELECT document FROM group_dispatches WHERE group_id=? AND status IN ('queued','running')",
            (group.id,),
        ).fetchall():
            from .contracts import GroupTaskDispatch
            dispatch = GroupTaskDispatch.model_validate_json(row["document"])
            dispatch.status = "cancelled"
            dispatch.error = "group dissolved"
            dispatch.updated_at = now
            dispatch.completed_at = now
            self.repo.save_dispatch(db, dispatch)
        self.repo.event(db, group, "group_dissolved", None, {"name": group.name}, recipients=[])
        return group

    def update_role(self, group_id: str, node_id: str, *, expected_role: str, role: str):
        member = GroupMember(node_id=node_id, role=role)
        with self.repo.transaction() as db:
            group = self.repo.read(db, group_id)
            current = next((item for item in group.members if item.node_id == node_id), None)
            if current is None:
                raise GroupConflict("node is no longer a member of this group")
            if current.role != expected_role:
                raise GroupConflict("member role changed; refresh before editing")
            if current.role == member.role:
                return group
            current.role = member.role
            self.repo.save(db, group)
            self.repo.event(db, group, "member_role_updated", None, {"member": member.model_dump()}, recipients=[])
            return group

    def set_leader(self, group_id: str, *, expected_leader_id: str | None, leader_id: str):
        with self.repo.transaction() as db:
            group = self.repo.read(db, group_id)
            if group.leader_id != expected_leader_id:
                raise GroupConflict("组长已被修改，请刷新后重试。")
            if leader_id not in {member.node_id for member in group.members}:
                raise GroupConflict("只能将当前组员设为组长。")
            if group.leader_id == leader_id:
                return group
            if group.kind == "board":
                if db.execute(
                    "SELECT 1 FROM members WHERE node_id=? AND role='leader' AND group_id!=?",
                    (leader_id, group.id),
                ).fetchone():
                    raise GroupConflict("该成员已经是其他分组的组长，不能重复设为组长。")
                if group.leader_id is not None and db.execute(
                    "SELECT 1 FROM members WHERE node_id=? AND role='member' AND group_id!=?",
                    (group.leader_id, group.id),
                ).fetchone():
                    raise GroupConflict("原组长已隶属上级分组，请先调整上级分组关系后再更换组长。")
                if group.leader_id is not None:
                    db.execute(
                        "UPDATE members SET role='member' WHERE node_id=? AND group_id=?",
                        (group.leader_id, group.id),
                    )
                db.execute(
                    "UPDATE members SET role='leader' WHERE node_id=? AND group_id=?",
                    (leader_id, group.id),
                )
            group.leader_id = leader_id
            self.repo.save(db, group)
            self.repo.event(db, group, "group_leader_changed", None,
                            {"leader_id": leader_id}, recipients=[])
            return group

    def dissolve(self, group_id: str, expected_revision: int):
        with self.repo.transaction() as db:
            group = self.repo.read(db, group_id)
            if group.revision != expected_revision:
                raise GroupConflict("group changed; refresh before dissolving")
            return self._dissolve_in_tx(db, group)

    def protect_member_history(self, node_id: str):
        """Keep history private when a member becomes private, even after it leaves."""
        with self.repo.transaction() as db:
            rows = db.execute("SELECT group_id FROM members WHERE node_id=?", (node_id,)).fetchall()
            groups = self.repo.member_chats(db, node_id)
            for row in rows:
                groups.append(self.repo.read(db, row[0]))
            for group in groups:
                if not group.private:
                    group.private = True
                    self.repo.save(db, group)
                    self.repo.event(db, group, "group_visibility_changed", None, {"private": True}, recipients=[])
