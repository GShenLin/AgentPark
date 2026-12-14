from __future__ import annotations

from .device_chat_contracts import ChatAck, ChatPacket, ChatRecall
from .device_chat_files import KEY


RECALL_SCHEMA = """
CREATE TABLE IF NOT EXISTS chat_recalls (
    room TEXT NOT NULL, sender TEXT NOT NULL, id TEXT NOT NULL, payload TEXT NOT NULL,
    PRIMARY KEY(room,sender,id)
);
CREATE TABLE IF NOT EXISTS chat_recall_outbox (
    room TEXT NOT NULL, sender TEXT NOT NULL, id TEXT NOT NULL,
    scope TEXT NOT NULL, target TEXT NOT NULL, delivered INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY(room,sender,id,target),
    FOREIGN KEY(room,sender,id) REFERENCES chat_recalls
);
CREATE TABLE IF NOT EXISTS chat_recall_versions (room TEXT PRIMARY KEY, version INTEGER NOT NULL);
"""


class ChatRecalls:
    """Durable sender-owned tombstones, independent of local history deletion.

    The original signed roster and recipient snapshot are retained. A recall can
    arrive before the message or after members leave, without restoring a room.
    """

    def __init__(self, store):
        self.store = store

    @staticmethod
    def contains(db, key) -> bool:
        return db.execute(f"SELECT 1 FROM chat_recalls WHERE {KEY}", key).fetchone() is not None

    @staticmethod
    def changed(db, room: str) -> None:
        db.execute("INSERT INTO chat_recall_versions VALUES (?,1) ON CONFLICT(room) "
                   "DO UPDATE SET version=version+1", (room,))

    @staticmethod
    def version(db, room: str) -> int:
        row = db.execute("SELECT version FROM chat_recall_versions WHERE room=?", (room,)).fetchone()
        return row[0] if row else 0

    def apply(self, db, recall: ChatRecall) -> None:
        key = (recall.room.id, recall.sender, recall.id)
        if self.contains(db, key):
            return
        db.execute("INSERT INTO chat_recalls VALUES (?,?,?,?)", (*key, recall.model_dump_json()))
        # Keep visibility unchanged: a remote recall must not undo local deletion.
        placeholder = ChatPacket(room=recall.room, sender=recall.sender, id=recall.id)
        db.execute("UPDATE packets SET payload=CASE WHEN visible=1 THEN ? ELSE '' END,unread=0 "
                   "WHERE room_id=? AND sender=? AND id=?",
                   (placeholder.model_dump_json(), *key))
        db.execute("UPDATE outbox SET state='recalled',error=NULL WHERE seq IN "
                   "(SELECT seq FROM packets WHERE room_id=? AND sender=? AND id=?)", key)
        db.execute("DELETE FROM chat_read_outbox WHERE seq IN "
                   "(SELECT seq FROM packets WHERE room_id=? AND sender=? AND id=?)", key)
        # Cascades remove both offsets and bytes, including partially staged files.
        db.execute(f"DELETE FROM chat_transfers WHERE {KEY}", key)
        self.changed(db, recall.room.id)

    def request(self, room_id: str, identifier: str) -> None:
        with self.store.connect(write=True) as db:
            self.store._active_room(db, room_id)
            key = (room_id, self.store.me, identifier)
            if self.contains(db, key):
                return
            row = db.execute("SELECT seq,payload FROM packets WHERE room_id=? AND sender=? AND id=? AND visible=1", key).fetchone()
            if row is None:
                raise KeyError("Only your own messages can be recalled.")
            packet = ChatPacket.model_validate_json(row["payload"])
            recall = ChatRecall(room=packet.room, sender=packet.sender, id=packet.id)
            self.apply(db, recall)
            db.execute("INSERT INTO chat_recall_outbox(room,sender,id,scope,target) "
                       "SELECT ?,?,?,scope,target FROM outbox WHERE seq=?", (*key, row["seq"]))

    def receive(self, recall: ChatRecall) -> ChatAck:
        # The network layer verifies the authenticated sender and original roster.
        # Current membership is deliberately not required for erasing old content.
        with self.store.connect(write=True) as db:
            current = self.store._room(db, recall.room.id)
            if current and (current.scope != recall.room.scope or current.owner_key != recall.room.owner_key):
                return ChatAck(id=recall.id, error="room_conflict")
            self.apply(db, recall)
        return ChatAck(id=recall.id)

    def targets(self, scope: str) -> list[str]:
        with self.store.connect() as db:
            return [row[0] for row in db.execute(
                "SELECT DISTINCT target FROM chat_recall_outbox WHERE scope=? AND delivered=0", (scope,))]

    def next(self, scope: str, target: str) -> ChatRecall | None:
        with self.store.connect() as db:
            row = db.execute("SELECT r.payload FROM chat_recall_outbox o JOIN chat_recalls r USING(room,sender,id) "
                             "WHERE o.scope=? AND o.target=? AND o.delivered=0 ORDER BY o.rowid LIMIT 1", (scope, target)).fetchone()
            return ChatRecall.model_validate_json(row[0]) if row else None

    def complete(self, recall: ChatRecall, target: str) -> None:
        with self.store.connect(write=True) as db:
            if db.execute("UPDATE chat_recall_outbox SET delivered=1 "
                          f"WHERE {KEY} AND target=? AND delivered=0",
                          (recall.room.id, recall.sender, recall.id, target)).rowcount:
                self.changed(db, recall.room.id)

    @staticmethod
    def pending(db, key) -> int:
        return db.execute(f"SELECT COUNT(*) FROM chat_recall_outbox WHERE {KEY} AND delivered=0", key).fetchone()[0]
