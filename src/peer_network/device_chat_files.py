from __future__ import annotations

import sqlite3
import time

from .device_chat_contracts import FILE_CHUNK, ChatFile, ChatManifest, ChatPacket


FILE_SCHEMA = """
CREATE TABLE IF NOT EXISTS chat_transfers (
    room TEXT NOT NULL, sender TEXT NOT NULL, id TEXT NOT NULL,
    manifest TEXT NOT NULL, state TEXT NOT NULL, touched INTEGER NOT NULL,
    PRIMARY KEY(room,sender,id)
);
CREATE TABLE IF NOT EXISTS chat_transfer_files (
    room TEXT NOT NULL, sender TEXT NOT NULL, id TEXT NOT NULL, position INTEGER NOT NULL,
    offset INTEGER NOT NULL, preview_type TEXT,
    PRIMARY KEY(room,sender,id,position),
    FOREIGN KEY(room,sender,id) REFERENCES chat_transfers ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS chat_transfer_chunks (
    room TEXT NOT NULL, sender TEXT NOT NULL, id TEXT NOT NULL, position INTEGER NOT NULL,
    offset INTEGER NOT NULL, content BLOB NOT NULL,
    PRIMARY KEY(room,sender,id,position,offset),
    FOREIGN KEY(room,sender,id,position) REFERENCES chat_transfer_files ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS chat_transfer_expiry ON chat_transfers(touched) WHERE state='staged';
"""
KEY = 'room=? AND sender=? AND id=?'
TransferKey = tuple[str, str, str]


def raster_type(data: bytes) -> str | None:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "image/webp"
    return None


class TransferFiles:
    """All staged bytes and offsets are committed in the same SQLite transaction."""

    @staticmethod
    def lookup(db: sqlite3.Connection, key: TransferKey) -> tuple[ChatManifest | None, str]:
        row = db.execute(f"SELECT manifest,state FROM chat_transfers WHERE {KEY}", key).fetchone()
        if row is None:
            return None, "missing"
        return (ChatManifest.model_validate_json(row[0]) if row[1] != "cancelled" else None), row[1]

    @staticmethod
    def offsets(db: sqlite3.Connection, key: TransferKey) -> list[int]:
        return [row[0] for row in db.execute(f"SELECT offset FROM chat_transfer_files WHERE {KEY} ORDER BY position", key)]

    def offer(self, db: sqlite3.Connection, key: TransferKey, manifest: ChatManifest) -> list[int]:
        existing, state = self.lookup(db, key)
        if state == "cancelled":
            raise ValueError("This transfer was cancelled.")
        if existing is not None and existing != manifest:
            raise ValueError("This transfer ID is already used for a different attachment list.")
        if existing is None:
            db.execute("INSERT INTO chat_transfers VALUES (?,?,?,?,?,?)", (*key, manifest.model_dump_json(), "staged", int(time.time())))
            db.executemany("INSERT INTO chat_transfer_files VALUES (?,?,?,?,0,NULL)",
                           [(*key, pos) for pos in range(len(manifest.attachments))])
        elif state == "staged":
            db.execute(f"UPDATE chat_transfers SET touched=? WHERE {KEY}", (int(time.time()), *key))
        return self.offsets(db, key)

    def chunk(self, db: sqlite3.Connection, key: TransferKey, position: int, offset: int, data: bytes) -> list[int]:
        manifest, state = self.lookup(db, key)
        if manifest is None or position >= len(manifest.attachments):
            raise ValueError("No active attachment at this position.")
        expected = min(FILE_CHUNK, manifest.attachments[position].size - offset)
        if offset < 0 or offset % FILE_CHUNK or expected <= 0 or len(data) != expected:
            raise ValueError("Invalid attachment chunk length or offset.")
        offsets = self.offsets(db, key)
        if offset < offsets[position]:
            if self.read(db, key, position, offset) != data:
                raise ValueError("Attachment retry contains different bytes.")
            return offsets
        if offset != offsets[position] or state != "staged":
            raise ValueError("Attachment chunks must be written in order.")
        db.execute("INSERT INTO chat_transfer_chunks VALUES (?,?,?,?,?,?)", (*key, position, offset, data))
        offsets[position] += len(data)
        db.execute(f"UPDATE chat_transfer_files SET offset=?,preview_type=coalesce(preview_type,?) WHERE {KEY} AND position=?",
                   (offsets[position], raster_type(data) if not offset else None, *key, position))
        db.execute(f"UPDATE chat_transfers SET touched=? WHERE {KEY}", (int(time.time()), *key))
        return offsets

    @staticmethod
    def read(db: sqlite3.Connection, key: TransferKey, position: int, offset: int) -> bytes:
        row = db.execute(f"SELECT content FROM chat_transfer_chunks WHERE {KEY} AND position=? AND offset=?",
                         (*key, position, offset)).fetchone()
        if row is None:
            raise KeyError("Attachment chunk not found.")
        return row[0]

    def finish(self, db: sqlite3.Connection, key: TransferKey, manifest: ChatManifest) -> None:
        existing, state = self.lookup(db, key)
        if state != "staged" or existing != manifest or self.offsets(db, key) != [file.size for file in manifest.attachments]:
            raise ValueError("The files have not been fully transferred.")
        db.execute(f"UPDATE chat_transfers SET state='committed' WHERE {KEY}", key)

    def cancel(self, db: sqlite3.Connection, key: TransferKey) -> bool:
        _, state = self.lookup(db, key)
        if state in ("committed", "discarded"):
            return False
        db.execute(f"DELETE FROM chat_transfer_files WHERE {KEY}", key)
        db.execute("INSERT INTO chat_transfers VALUES (?,?,?,'','cancelled',?) ON CONFLICT(room,sender,id) "
                   "DO UPDATE SET state='cancelled',manifest=''", (*key, int(time.time())))
        return True

    @staticmethod
    def discard_committed(db: sqlite3.Connection, key: TransferKey) -> None:
        # Retain the manifest and offsets as a receipt for retries, not the attachment bytes.
        if db.execute(f"UPDATE chat_transfers SET state='discarded' WHERE {KEY} AND state='committed'", key).rowcount:
            db.execute(f"DELETE FROM chat_transfer_chunks WHERE {KEY}", key)

    @staticmethod
    def discard_drafts(db: sqlite3.Connection, room: str, sender: str) -> None:
        db.execute("DELETE FROM chat_transfers WHERE room=? AND sender=? AND state='staged'", (room, sender))

    @staticmethod
    def expire(db: sqlite3.Connection) -> None:
        db.execute("DELETE FROM chat_transfers WHERE state='staged' AND touched < ?", (int(time.time()) - 7 * 86400,))

    def migrate_embedded_files(self, db: sqlite3.Connection) -> None:
        """Move v2 history and queued bytes once; never use the old table at runtime."""
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='chat_files'").fetchone():
            return
        sequences = db.execute("SELECT DISTINCT seq FROM chat_files ORDER BY seq")
        for (seq,) in sequences:
            payload = db.execute("SELECT payload FROM packets WHERE seq=?", (seq,)).fetchone()[0]
            packet = ChatPacket.model_validate_json(payload)
            manifest = ChatManifest(attachments=[ChatFile(name=name, size=size) for name, size in db.execute(
                "SELECT name,length(content) FROM chat_files WHERE seq=? ORDER BY position", (seq,)
            )])
            key = (packet.room.id, packet.sender, packet.id)
            self.offer(db, key, manifest)
            for position, file in enumerate(manifest.attachments):
                for offset in range(0, file.size, FILE_CHUNK):
                    data = db.execute("SELECT substr(content,?,?) FROM chat_files WHERE seq=? AND position=?",
                                      (offset + 1, FILE_CHUNK, seq, position)).fetchone()[0]
                    self.chunk(db, key, position, offset, data)
            self.finish(db, key, manifest)
            db.execute("UPDATE packets SET payload=? WHERE seq=?",
                       (packet.model_copy(update={"attachments": manifest.attachments}).model_dump_json(), seq))
        db.execute("DROP TABLE chat_files")
