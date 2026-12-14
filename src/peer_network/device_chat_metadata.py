from __future__ import annotations

from .device_chat_contracts import READ_BATCH, ChatAvatar, ChatReadReceipt


METADATA_SCHEMA = """
CREATE TABLE IF NOT EXISTS chat_avatars (
    peer TEXT PRIMARY KEY, avatar TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS chat_read_outbox (
    seq INTEGER PRIMARY KEY REFERENCES packets(seq), scope TEXT NOT NULL, target TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS chat_read_pending ON chat_read_outbox(scope,target,seq);
"""


class ChatMetadata:
    def __init__(self, connect):
        self.connect = connect

    @staticmethod
    def restore_read_receipts(db, me: str) -> None:
        if db.execute("PRAGMA user_version").fetchone()[0] >= 1:
            return
        # Older readers cleared unread before they could queue a receipt.
        db.execute("""INSERT OR IGNORE INTO chat_read_outbox
                      SELECT p.seq,r.scope,p.sender FROM packets p JOIN rooms r ON r.id=p.room_id
                      WHERE p.visible=1 AND p.unread=0 AND p.sender!=?""", (me,))
        db.execute("PRAGMA user_version=1")

    def avatars(self) -> dict[str, ChatAvatar]:
        with self.connect() as db:
            return dict(db.execute("SELECT peer, avatar FROM chat_avatars").fetchall())

    def avatar(self, peer: str) -> ChatAvatar:
        with self.connect() as db:
            row = db.execute("SELECT avatar FROM chat_avatars WHERE peer=?", (peer,)).fetchone()
            return row[0] if row else "device"

    def set_avatar(self, peer: str, avatar: ChatAvatar) -> None:
        with self.connect(write=True) as db:
            db.execute("""INSERT INTO chat_avatars VALUES (?, ?) ON CONFLICT(peer)
                       DO UPDATE SET avatar=excluded.avatar WHERE avatar!=excluded.avatar""", (peer, avatar))

    def mark_read(self, room_id: str, through: int) -> None:
        with self.connect(write=True) as db:
            db.execute("""INSERT INTO chat_read_outbox
                          SELECT p.seq,r.scope,p.sender FROM packets p JOIN rooms r ON r.id=p.room_id
                          WHERE p.room_id=? AND p.seq<=? AND p.unread=1""", (room_id, through))
            db.execute("UPDATE packets SET unread=0 WHERE room_id=? AND seq<=? AND unread=1", (room_id, through))

    def receipt_targets(self, scope: str) -> set[str]:
        with self.connect() as db:
            return {row[0] for row in db.execute("SELECT DISTINCT target FROM chat_read_outbox WHERE scope=?", (scope,))}

    def next_receipt(self, scope: str, target: str) -> tuple[list[int], ChatReadReceipt] | None:
        with self.connect() as db:
            rows = db.execute("""SELECT r.seq,p.room_id,p.id FROM chat_read_outbox r JOIN packets p ON p.seq=r.seq
                               WHERE r.scope=? AND r.target=? ORDER BY r.seq LIMIT ?""", (scope, target, READ_BATCH)).fetchall()
            if not rows:
                return None
            room_id = rows[0]["room_id"]
            batch = [row for row in rows if row["room_id"] == room_id]
            return [row["seq"] for row in batch], ChatReadReceipt(
                scope=scope, room_id=room_id, messages=[row["id"] for row in batch])

    def complete_receipt(self, seqs: list[int]) -> None:
        with self.connect(write=True) as db:
            db.executemany("DELETE FROM chat_read_outbox WHERE seq=?", [(seq,) for seq in seqs])

    def accept_receipt(self, target: str, me: str, receipt: ChatReadReceipt) -> None:
        with self.connect(write=True) as db:
            db.executemany("""UPDATE outbox SET state='read',error=NULL
                           WHERE scope=? AND target=? AND state IN ('delivered','pending','cancelling')
                           AND seq=(SELECT seq FROM packets WHERE room_id=? AND sender=? AND id=? AND visible=1)""",
                           [(receipt.scope, target, receipt.room_id, me, message) for message in receipt.messages])
