"""Durable notifications, referenced by queue items rather than copied into them."""
from __future__ import annotations

import hashlib
import json

from pydantic import Field

from .contracts import Contract, GroupNotFound, GroupPermissionError, Identifier
from .repository import GroupRepository, timestamp
from .task_notifications import ready


class DeliveryReference(Contract):
    """A task delivery references one event; a chat delivery anchors a message batch."""
    group_id: Identifier
    event_seqs: list[int] = Field(min_length=1, max_length=1)


TASK_EVENTS = ('task_created', 'task_updated', 'task_ready')


class GroupDelivery:
    def __init__(self, repository: GroupRepository):
        self.repo = repository

    def batches(self, limit: int = 500):
        return [{"node_id": item["node_id"], "access_role": item["payload"]["_access_role"],
                 "task_title": item["payload"]["task"]["title"] if item["kind"] in TASK_EVENTS else None,
                 "chat_title": item["chat_title"],
                 "reference": DeliveryReference(group_id=item["group_id"], event_seqs=[item["seq"]])}
                for item in self.repo.pending_deliveries(limit, dispatchable=True)]

    @staticmethod
    def request_id(node_id: str, reference: DeliveryReference) -> str:
        encoded = node_id + ":" + reference.model_dump_json()
        return "group-" + hashlib.sha256(encoded.encode("utf-8")).hexdigest()

    def resolve(self, node_id: str, reference: DeliveryReference) -> list[dict]:
        """Revalidate at execution time; stale queued references reveal no content."""
        with self.repo.transaction() as db:
            anchor = db.execute("""SELECT e.* FROM events e JOIN deliveries d ON e.seq=d.event_seq
                WHERE e.group_id=? AND d.node_id=? AND d.state='pending' AND e.seq=?""",
                (reference.group_id, node_id, reference.event_seqs[0])).fetchone()
            if anchor is None:
                return []
            try:
                group = self.repo.read(db, reference.group_id, node_id)
            except (GroupNotFound, GroupPermissionError):
                db.execute("UPDATE deliveries SET state='cancelled' WHERE event_seq=? AND node_id=?",
                           (anchor['seq'], node_id))
                return []
            rows = [anchor]
            if group.kind == 'board' and anchor['kind'] == 'message':
                role = json.loads(anchor['payload'])['_access_role']
                rows = db.execute("""SELECT e.* FROM events e JOIN deliveries d ON e.seq=d.event_seq
                    WHERE e.group_id=? AND d.node_id=? AND d.state='pending' AND e.kind='message'
                    AND json_extract(e.payload, '$._access_role')=? ORDER BY e.seq LIMIT 100""",
                    (reference.group_id, node_id, role)).fetchall()
            resolved = []
            for row in rows:
                event = dict(row)
                event["payload"] = json.loads(event["payload"])
                if event['kind'] in TASK_EVENTS:
                    task_id = event['payload']['task']['id']
                    task = next((t for t in group.tasks if t.id == task_id), None)
                    superseded = db.execute("""SELECT 1 FROM events e JOIN deliveries d ON e.seq=d.event_seq
                        WHERE e.group_id=? AND d.node_id=? AND d.state='pending' AND e.seq>?
                        AND json_extract(e.payload,'$.task.id')=? LIMIT 1""",
                        (reference.group_id, node_id, event['seq'], task_id)).fetchone()
                    if superseded or task is None or task.owner_id != node_id or not ready(group, task):
                        db.execute("UPDATE deliveries SET state='cancelled' WHERE event_seq=? AND node_id=?",
                                   (event['seq'], node_id))
                        continue
                resolved.append(event)
            return resolved

    def mark_started(self, node_id: str, events: list[dict]):
        with self.repo.transaction() as db:
            db.executemany("INSERT OR IGNORE INTO delivery_progress VALUES(?,?,?)",
                           [(e['seq'], node_id, timestamp()) for e in events])

    def user_followups(self, node_id: str, group_id: str, known: set[int], access_role: str) -> list[dict]:
        with self.repo.connect() as db:
            self.repo.read(db, group_id, node_id)
            rows = db.execute("""SELECT e.* FROM events e JOIN deliveries d ON e.seq=d.event_seq
                WHERE e.group_id=? AND d.node_id=? AND d.state='pending' AND e.kind='message'
                AND e.actor_id IS NULL AND json_extract(e.payload,'$._access_role')=?
                ORDER BY e.seq""", (group_id, node_id, access_role)).fetchall()
            return [{**dict(r), 'payload': json.loads(r['payload'])} for r in rows if r['seq'] not in known][:16]

    def complete(self, node_id: str, events: list[dict], *, error: str | None = None, reply: str | None = None):
        # Delivered means the consumer attempted this notification. Terminal
        # provider failures remain visible; do not silently replay costly writes.
        with self.repo.transaction() as db:
            user_events = [e for e in events if e['actor_id'] is None and (
                e['kind'] == 'message' or (e['kind'] in TASK_EVENTS
                and node_id in e['payload']['action_tasks']))
                and db.execute("SELECT 1 FROM deliveries WHERE event_seq=? AND node_id=? AND state='pending'",
                               (e['seq'], node_id)).fetchone()]
            user_seqs = [e['seq'] for e in user_events]
            task_ids = sorted({task_id for e in user_events if e['kind'] != 'message'
                               for task_id in e['payload']['action_tasks'][node_id]})
            if reply and error is None and user_seqs:
                group_id = events[0]['group_id']
                try:
                    group = self.repo.read(db, group_id, node_id)
                except (GroupNotFound, GroupPermissionError):
                    group = None  # The conversation or membership can end while the node runs.
                if group is not None:
                    self.repo.event(db, group, 'reply', node_id,
                        {'text': reply, 'request_seqs': user_seqs, 'task_ids': task_ids}, recipients=[])
            db.executemany("""UPDATE deliveries SET state='delivered', attempts=attempts+1,last_error=?
                WHERE event_seq=? AND node_id=? AND state='pending'""",
                [(error, event["seq"], node_id) for event in events])

    def status(self, group_id: str):
        with self.repo.connect() as db:
            self.repo.read(db, group_id)
            return [dict(row) for row in db.execute("""SELECT d.*,p.started_at FROM deliveries d LEFT JOIN delivery_progress p
                ON p.event_seq=d.event_seq AND p.node_id=d.node_id JOIN events e
                ON e.seq=d.event_seq WHERE e.group_id=? ORDER BY e.seq DESC,d.node_id LIMIT 500""", (group_id,))]

    def latest_sequence(self) -> int:
        with self.repo.connect() as db:
            return int(db.execute("SELECT COALESCE(MAX(seq),0) FROM events").fetchone()[0])


def render_notifications(events: list[dict]) -> str:
    from .settings import read_group_settings
    settings = read_group_settings()
    return settings.notification_prompt + "\n" + json.dumps({
        "task_notifications": settings.task_notifications.model_dump(), "events": events,
    }, ensure_ascii=False)
