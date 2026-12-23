from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from src.sqlite_runtime import connect_sqlite

from .contracts import AgentGroup, GroupConflict, GroupKind, GroupNotFound, GroupPermissionError, GroupTaskDispatch
from .migrations import (
    add_group_dispatches_table,
    split_dependency_deliveries,
    upgrade_group_leaders,
    upgrade_multi_group_members,
    upgrade_nested_group_members,
    upgrade_task_notifications,
)


def timestamp() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


class GroupRepository:
    """One graph's durable board, membership index, ordered events and outbox.

    BEGIN IMMEDIATE serializes writers across processes. The membership index and
    document are updated in the same transaction, as are events and recipients.
    No mutation rewrites the graph's canvas/configuration file.
    """

    def __init__(self, graph_directory: Path, *, access_role: str = "developer"):
        if access_role not in ("developer", "nondeveloper"):
            raise ValueError("unknown collaboration access role")
        self.access_role = access_role
        self.path = graph_directory / "groups.sqlite3"
        if not graph_directory.is_dir():
            raise GroupNotFound("graph directory does not exist")
        with self.connect() as db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version not in (0, 1, 2, 3, 4, 5, 6, 7, 8, 9):
                raise GroupConflict(f"unsupported group store version: {version}")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS groups (
                    id TEXT PRIMARY KEY, document TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS members (
                    node_id TEXT NOT NULL,
                    group_id TEXT NOT NULL REFERENCES groups(id),
                    role TEXT NOT NULL DEFAULT 'member' CHECK(role IN ('leader', 'member')),
                    PRIMARY KEY(node_id, group_id)
                );
                CREATE TABLE IF NOT EXISTS events (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    group_id TEXT NOT NULL REFERENCES groups(id),
                    kind TEXT NOT NULL, actor_id TEXT, payload TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS events_by_group ON events(group_id, seq);
                CREATE TABLE IF NOT EXISTS deliveries (
                    event_seq INTEGER NOT NULL REFERENCES events(seq),
                    node_id TEXT NOT NULL,
                    state TEXT NOT NULL DEFAULT 'pending'
                        CHECK(state IN ('pending', 'delivered', 'cancelled')),
                    attempts INTEGER NOT NULL DEFAULT 0,
                    last_error TEXT,
                    PRIMARY KEY(event_seq, node_id)
                );
                CREATE TABLE IF NOT EXISTS delivery_progress (
                    event_seq INTEGER NOT NULL, node_id TEXT NOT NULL,
                    started_at TEXT NOT NULL,
                    PRIMARY KEY(event_seq,node_id),
                    FOREIGN KEY(event_seq,node_id) REFERENCES deliveries(event_seq,node_id) ON UPDATE CASCADE ON DELETE CASCADE
                );
                CREATE TABLE IF NOT EXISTS message_requests (
                    group_id TEXT NOT NULL, actor_key TEXT NOT NULL,
                    request_id TEXT NOT NULL, command TEXT NOT NULL,
                    event_seq INTEGER NOT NULL REFERENCES events(seq),
                    PRIMARY KEY(group_id, actor_key, request_id)
                );
                CREATE TABLE IF NOT EXISTS group_dispatches (
                    id TEXT PRIMARY KEY,
                    group_id TEXT NOT NULL REFERENCES groups(id),
                    leader_node_id TEXT NOT NULL,
                    leader_session_id TEXT NOT NULL,
                    member_node_id TEXT NOT NULL,
                    member_session_id TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL
                        CHECK(status IN ('queued', 'running', 'completed', 'failed', 'cancelled')),
                    document TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS group_dispatches_by_group
                    ON group_dispatches(group_id, created_at DESC);
                CREATE INDEX IF NOT EXISTS group_dispatches_by_member
                    ON group_dispatches(member_node_id, status);

            """)
            if version < 2:
                # One-time upgrade: structural history must not restart models,
                # including outbox entries made before this policy was corrected.
                db.executescript("""
                    BEGIN IMMEDIATE;
                    UPDATE deliveries SET state='cancelled'
                    WHERE state='pending' AND event_seq IN (
                        SELECT seq FROM events WHERE kind IN (
                            'group_created', 'group_dissolved', 'member_joined',
                            'member_left', 'member_restored', 'member_renamed',
                            'member_role_updated', 'group_visibility_changed'
                        )
                    );
                    PRAGMA user_version=2;
                    COMMIT;
                """)

            if version < 4:
                upgrade_task_notifications(db)
            if version < 5:
                upgrade_group_leaders(db)
            if version < 6:
                split_dependency_deliveries(db)
            if version < 7:
                add_group_dispatches_table(db)
            if version < 8:
                upgrade_nested_group_members(db)
            if version < 9:
                upgrade_multi_group_members(db)

    @contextmanager
    def connect(self):
        db = connect_sqlite(
            self.path,
            timeout=15.0,
            isolation_level=None,
            foreign_keys=True,
            row_factory=sqlite3.Row,
        )
        try:
            yield db
        finally:
            db.close()

    @contextmanager
    def transaction(self):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                yield db
                db.commit()
            except BaseException:
                db.rollback()
                raise

    @staticmethod
    def read(db, group_id: str, actor_id: str | None = None) -> AgentGroup:
        row = db.execute("SELECT document FROM groups WHERE id=?", (group_id,)).fetchone()
        if row is None:
            raise GroupNotFound("group not found")
        group = AgentGroup.model_validate_json(row["document"])
        if group.dissolved:
            raise GroupNotFound("group has been dissolved")
        if actor_id is not None and actor_id not in {m.node_id for m in group.members}:
            raise GroupPermissionError("actor is not a current group member")
        return group

    @staticmethod
    def save(db, group: AgentGroup, *, bump: bool = True):
        if bump:
            group.revision += 1
            group.updated_at = timestamp()
        db.execute("INSERT INTO groups VALUES (?, ?) ON CONFLICT(id) DO UPDATE SET document=excluded.document",
                   (group.id, group.model_dump_json()))

    def event(self, db, group: AgentGroup, kind: str, actor_id: str | None, payload: dict,
              *, recipients: list[str], notify_actor: bool = False) -> dict:
        created = timestamp()
        payload = {**payload, "group_revision": group.revision, "_access_role": self.access_role}
        cursor = db.execute("INSERT INTO events(group_id,kind,actor_id,payload,created_at) VALUES(?,?,?,?,?)",
                            (group.id, kind, actor_id, json.dumps(payload, ensure_ascii=False), created))
        seq = cursor.lastrowid
        targets = recipients
        db.executemany("INSERT INTO deliveries(event_seq,node_id) VALUES(?,?)",
                       [(seq, target) for target in set(targets) if notify_actor or target != actor_id])
        return {"seq": seq, "group_id": group.id, "kind": kind, "actor_id": actor_id,
                "payload": payload, "created_at": created}

    def get(self, group_id: str, actor_id: str | None = None) -> AgentGroup:
        with self.connect() as db:
            return self.read(db, group_id, actor_id)

    def list(self, *, kind: GroupKind = 'board') -> list[AgentGroup]:
        with self.connect() as db:
            groups = [AgentGroup.model_validate_json(r[0]) for r in db.execute("SELECT document FROM groups ORDER BY rowid")]
        return [group for group in groups if not group.dissolved and group.kind == kind]

    @staticmethod
    def member_chats(db, node_id: str) -> list[AgentGroup]:
        rows = db.execute("""SELECT document FROM groups
            WHERE json_extract(document, '$.kind') = 'chat' AND json_extract(document, '$.dissolved') = 0
            AND EXISTS (SELECT 1 FROM json_each(document, '$.members') AS member
                        WHERE json_extract(member.value, '$.node_id') = ?)""", (node_id,))
        return [AgentGroup.model_validate_json(row[0]) for row in rows]

    @staticmethod
    def member_role(group: AgentGroup, node_id: str) -> str:
        return "leader" if group.leader_id == node_id else "member"

    def node_group_roles(self, node_id: str) -> tuple[AgentGroup | None, list[AgentGroup]]:
        """Return (led_group, parent_groups) for node_id across active board groups."""
        with self.connect() as db:
            rows = db.execute(
                """SELECT m.group_id, m.role
                   FROM members m
                   JOIN groups g ON g.id = m.group_id
                   WHERE m.node_id = ?
                   ORDER BY g.rowid""",
                (node_id,),
            ).fetchall()
            led: AgentGroup | None = None
            parents: list[AgentGroup] = []
            for row in rows:
                group = self.read(db, row["group_id"], node_id)
                if row["role"] == "leader":
                    led = group
                else:
                    parents.append(group)
            return led, parents

    def led_group(self, node_id: str) -> AgentGroup | None:
        with self.connect() as db:
            row = db.execute(
                "SELECT group_id FROM members WHERE node_id=? AND role='leader'",
                (node_id,),
            ).fetchone()
            return self.read(db, row[0], node_id) if row else None

    def parent_groups(self, node_id: str) -> list[AgentGroup]:
        with self.connect() as db:
            rows = db.execute(
                """SELECT m.group_id
                   FROM members m
                   JOIN groups g ON g.id = m.group_id
                   WHERE m.node_id = ? AND m.role = 'member'
                   ORDER BY g.rowid""",
                (node_id,),
            ).fetchall()
            return [self.read(db, row[0], node_id) for row in rows]

    def member_groups(self, node_id: str) -> list[AgentGroup]:
        led, parents = self.node_group_roles(node_id)
        return ([led] if led is not None else []) + parents

    def member_group(self, node_id: str) -> AgentGroup | None:
        led, parents = self.node_group_roles(node_id)
        if led is not None:
            return led
        return parents[0] if parents else None

    def events(self, group_id: str, actor_id: str | None = None, *, after: int = 0, limit: int = 100, latest: bool = False, before: int = 0):
        if after < 0 or not 1 <= limit <= 500:
            raise ValueError("invalid event pagination")
        with self.connect() as db:
            self.read(db, group_id, actor_id)
            if latest or before:
                rows = db.execute("SELECT * FROM events WHERE group_id=? AND (?=0 OR seq<?) ORDER BY seq DESC LIMIT ?",
                                  (group_id, before, before, limit)).fetchall()[::-1]
            else:
                rows = db.execute("SELECT * FROM events WHERE group_id=? AND seq>? ORDER BY seq LIMIT ?",
                                  (group_id, after, limit)).fetchall()
            result = []
            for row in rows:
                item = dict(row)
                item["payload"] = json.loads(item["payload"])
                recipient = item["payload"].get("recipient_id")
                recipient_ids = item["payload"].get("recipient_ids") or ([recipient] if recipient else [])
                if (actor_id is None or item["actor_id"] is None or not recipient_ids
                        or actor_id in recipient_ids or actor_id == item["actor_id"]):
                    result.append(item)
            oldest = rows[0]["seq"] if rows else 0
            has_older = bool(oldest and db.execute("SELECT 1 FROM events WHERE group_id=? AND seq<? LIMIT 1",
                                                 (group_id, oldest)).fetchone())
            return {"events": result, "cursor": rows[-1]["seq"] if rows else after, "has_older": has_older}

    def pending_deliveries(self, limit: int = 100, *, dispatchable: bool = False):
        with self.connect() as db:
            rows = db.execute("""WITH pending AS (
                SELECT e.*,d.node_id,d.attempts,d.last_error,
                    ROW_NUMBER() OVER(PARTITION BY e.group_id,d.node_id,
                        json_extract(e.payload,'$.task.id'),
                        CASE WHEN e.kind='message' THEN json_extract(e.payload,'$._access_role') END
                        ORDER BY e.seq) AS lane_position
                FROM deliveries d JOIN events e ON e.seq=d.event_seq WHERE d.state='pending'
                ), candidates AS (
                    SELECT *, ROW_NUMBER() OVER(PARTITION BY group_id,node_id ORDER BY seq) AS delivery_slot
                    FROM pending WHERE NOT ? OR lane_position=1
                ) SELECT seq,group_id,kind,actor_id,payload,candidates.created_at,node_id,attempts,last_error,
                    CASE WHEN json_extract(groups.document,'$.kind')='chat'
                         THEN json_extract(groups.document,'$.name') END AS chat_title
                FROM candidates JOIN groups ON candidates.group_id=groups.id
                ORDER BY delivery_slot,seq,node_id LIMIT ?""", (dispatchable, limit)).fetchall()
            return [{**dict(row), "payload": json.loads(row["payload"])} for row in rows]

    def record_delivery(self, seq: int, node_id: str, *, error: str | None = None):
        with self.transaction() as db:
            result = db.execute("""UPDATE deliveries SET attempts=attempts+1,last_error=?,state=?
                WHERE event_seq=? AND node_id=? AND state='pending'""",
                (error, "pending" if error is not None else "delivered", seq, node_id))
            return result.rowcount == 1

    @staticmethod
    def save_dispatch(db, dispatch: GroupTaskDispatch) -> GroupTaskDispatch:
        db.execute("""INSERT INTO group_dispatches(
                id, group_id, leader_node_id, leader_session_id, member_node_id,
                member_session_id, status, document, created_at, updated_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(id) DO UPDATE SET
                member_session_id=excluded.member_session_id,
                status=excluded.status,
                document=excluded.document,
                updated_at=excluded.updated_at""", (
            dispatch.id, dispatch.group_id, dispatch.leader_node_id, dispatch.leader_session_id,
            dispatch.member_node_id, dispatch.member_session_id, dispatch.status,
            dispatch.model_dump_json(), dispatch.created_at, dispatch.updated_at,
        ))
        return dispatch

    @staticmethod
    def read_dispatch(db, dispatch_id: str) -> GroupTaskDispatch:
        row = db.execute("SELECT document FROM group_dispatches WHERE id=?", (dispatch_id,)).fetchone()
        if row is None:
            raise GroupNotFound("group task dispatch not found")
        return GroupTaskDispatch.model_validate_json(row["document"])

    def list_dispatches(
        self,
        group_id: str,
        *,
        member_id: str | None = None,
        status: str | None = None,
        limit: int = 30,
    ) -> list[GroupTaskDispatch]:
        clauses = ["group_id=?"]
        params: list[object] = [group_id]
        if member_id is not None:
            clauses.append("member_node_id=?")
            params.append(member_id)
        if status is not None:
            clauses.append("status=?")
            params.append(status)
        params.append(max(1, min(int(limit), 100)))
        query = f"SELECT document FROM group_dispatches WHERE {' AND '.join(clauses)} ORDER BY created_at DESC LIMIT ?"
        with self.connect() as db:
            rows = db.execute(query, params).fetchall()
        return [GroupTaskDispatch.model_validate_json(row["document"]) for row in rows]

    def get_dispatch_optional(self, dispatch_id: str) -> GroupTaskDispatch | None:
        clean_id = str(dispatch_id or "").strip()
        if not clean_id:
            return None
        with self.connect() as db:
            row = db.execute("SELECT document FROM group_dispatches WHERE id=?", (clean_id,)).fetchone()
        return GroupTaskDispatch.model_validate_json(row["document"]) if row is not None else None

    def list_dispatches_by_leader_session(
        self,
        group_id: str,
        leader_session_id: str,
        *,
        limit: int = 20,
    ) -> list[GroupTaskDispatch]:
        session = str(leader_session_id or "").strip()
        if not session:
            return []
        capped = max(1, min(int(limit), 100))
        with self.connect() as db:
            rows = db.execute(
                """SELECT document FROM group_dispatches
                   WHERE group_id=? AND leader_session_id=?
                   ORDER BY created_at DESC LIMIT ?""",
                (group_id, session, capped),
            ).fetchall()
        return [GroupTaskDispatch.model_validate_json(row["document"]) for row in rows]
