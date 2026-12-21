"""One-time conversions of durable notifications, not runtime legacy routing."""
import json

from .contracts import AgentGroup
from .task_notifications import ready


def upgrade_group_leaders(db):
    """Version 5: persist the first member as leader for existing groups.

    Previously submitted messages keep their original recipients and audit trail.
    """
    db.execute('BEGIN IMMEDIATE')
    try:
        if db.execute('PRAGMA user_version').fetchone()[0] < 5:
            for row in db.execute('SELECT id,document FROM groups').fetchall():
                document = json.loads(row['document'])
                if 'leader_id' not in document:
                    document['leader_id'] = document['members'][0]['node_id'] if document['members'] else None
                    db.execute('UPDATE groups SET document=? WHERE id=?',
                               (json.dumps(document, ensure_ascii=False), row['id']))
            db.execute('PRAGMA user_version=5')
        db.commit()
    except BaseException:
        db.rollback()
        raise


def upgrade_task_notifications(db):
    """Version 4: restrict pending old task broadcasts to still-relevant owners.

    Old records did not identify the task that each recipient should act on.
    Materialize that identity once from the persisted task and dependency graph;
    obsolete informational recipients are cancelled. User/peer messages are untouched.
    """
    db.execute('BEGIN IMMEDIATE')
    try:
        rows = db.execute("""SELECT DISTINCT e.seq,e.group_id,e.payload FROM events e
            JOIN deliveries d ON d.event_seq=e.seq WHERE d.state='pending'
            AND e.kind IN ('task_created','task_updated')""").fetchall()
        for row in rows:
            payload = json.loads(row['payload'])
            if 'action_tasks' in payload:
                continue
            document = db.execute('SELECT document FROM groups WHERE id=?', (row['group_id'],)).fetchone()[0]
            group = AgentGroup.model_validate_json(document)
            source = payload['task']
            members = {m.node_id for m in group.members}
            actions = {}
            for task in group.tasks:
                related = (source['id'] in task.dependencies if source['status'] == 'done'
                           else source['id'] == task.id)
                if not group.dissolved and related and task.owner_id in members and ready(group, task):
                    actions.setdefault(task.owner_id, []).append(task.id)
            payload['action_tasks'] = actions
            db.execute('UPDATE events SET payload=? WHERE seq=?',
                       (json.dumps(payload, ensure_ascii=False), row['seq']))
            recipients = db.execute("SELECT node_id FROM deliveries WHERE event_seq=? AND state='pending'",
                                    (row['seq'],)).fetchall()
            for recipient in recipients:
                if recipient['node_id'] not in actions:
                    db.execute("UPDATE deliveries SET state='cancelled' WHERE event_seq=? AND node_id=?",
                               (row['seq'], recipient['node_id']))
        db.execute('PRAGMA user_version=4')
        db.commit()
    except BaseException:
        db.rollback()
        raise


def split_dependency_deliveries(db):
    """Version 6: one pending dependency delivery per downstream task."""
    db.execute('BEGIN IMMEDIATE')
    try:
        if db.execute('PRAGMA user_version').fetchone()[0] < 6:
            rows = db.execute("""SELECT e.*,d.node_id,g.document FROM events e
                JOIN deliveries d ON d.event_seq=e.seq JOIN groups g ON g.id=e.group_id
                WHERE d.state='pending' AND e.kind='task_updated'
                AND json_extract(e.payload,'$.task.status')='done' ORDER BY e.seq""").fetchall()
            for row in rows:
                payload = json.loads(row['payload'])
                group = AgentGroup.model_validate_json(row['document'])
                node = row['node_id']
                targets = set(payload['action_tasks'].get(node, []))
                for task in group.tasks:
                    if group.dissolved or task.id not in targets or task.owner_id != node or not ready(group, task):
                        continue
                    action = {**payload, 'task': task.model_dump(), 'action_tasks': {node: [task.id]},
                              'dependency_id': payload['task']['id']}
                    event = db.execute("INSERT INTO events(group_id,kind,actor_id,payload,created_at) VALUES(?,?,?,?,?)",
                        (row['group_id'], 'task_ready', row['actor_id'], json.dumps(action, ensure_ascii=False), row['created_at']))
                    db.execute('INSERT INTO deliveries(event_seq,node_id) VALUES(?,?)', (event.lastrowid, node))
                db.execute("UPDATE deliveries SET state='cancelled' WHERE event_seq=? AND node_id=?", (row['seq'], node))
            db.execute('PRAGMA user_version=6')
        db.commit()
    except BaseException:
        db.rollback()
        raise


def add_group_dispatches_table(db):
    """Version 7: add leader-to-member task dispatch records."""
    db.execute('BEGIN IMMEDIATE')
    try:
        if db.execute('PRAGMA user_version').fetchone()[0] < 7:
            db.executescript("""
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
            db.execute('PRAGMA user_version=7')
        db.commit()
    except BaseException:
        db.rollback()
        raise


def upgrade_nested_group_members(db):
    """Version 8: allow a node to be both leader of one group and member of a parent group."""
    db.execute('BEGIN IMMEDIATE')
    try:
        if db.execute('PRAGMA user_version').fetchone()[0] < 8:
            columns = {row['name'] for row in db.execute('PRAGMA table_info(members)').fetchall()}
            if 'role' not in columns:
                db.execute("""
                    CREATE TABLE members_v8 (
                        node_id TEXT NOT NULL,
                        group_id TEXT NOT NULL REFERENCES groups(id),
                        role TEXT NOT NULL DEFAULT 'member' CHECK(role IN ('leader', 'member')),
                        PRIMARY KEY(node_id, group_id)
                    )
                """)
                rows = db.execute('SELECT id, document FROM groups').fetchall()
                for row in rows:
                    group = AgentGroup.model_validate_json(row['document'])
                    if group.dissolved or group.kind != 'board':
                        continue
                    for member in group.members:
                        role = 'leader' if member.node_id == group.leader_id else 'member'
                        db.execute(
                            'INSERT OR IGNORE INTO members_v8(node_id, group_id, role) VALUES(?, ?, ?)',
                            (member.node_id, group.id, role),
                        )
                db.execute('DROP TABLE members')
                db.execute('ALTER TABLE members_v8 RENAME TO members')
            db.execute("""
                CREATE UNIQUE INDEX IF NOT EXISTS members_unique_role_per_node
                    ON members(node_id, role)
            """)
            db.execute("""
                CREATE INDEX IF NOT EXISTS members_by_group
                    ON members(group_id)
            """)
            db.execute('PRAGMA user_version=8')
        db.commit()
    except BaseException:
        db.rollback()
        raise


def upgrade_multi_group_members(db):
    """Version 9: allow a node to be a member of multiple groups while leading at most one."""
    db.execute('BEGIN IMMEDIATE')
    try:
        if db.execute('PRAGMA user_version').fetchone()[0] < 9:
            db.execute('DROP INDEX IF EXISTS members_unique_role_per_node')
            db.execute("""
                CREATE UNIQUE INDEX IF NOT EXISTS members_unique_leader_per_node
                    ON members(node_id) WHERE role = 'leader'
            """)
            db.execute("""
                CREATE INDEX IF NOT EXISTS members_by_node
                    ON members(node_id, role)
            """)
            db.execute("""
                CREATE INDEX IF NOT EXISTS members_by_group
                    ON members(group_id)
            """)
            db.execute('PRAGMA user_version=9')
        db.commit()
    except BaseException:
        db.rollback()
        raise
