from __future__ import annotations

import hashlib
import sqlite3

from .device_chat_contracts import ChatPacket
from .device_chat_files import TransferFiles
from .identity import canonical


DELETION_SCHEMA = """
CREATE TABLE IF NOT EXISTS chat_hidden_rooms (room_id TEXT PRIMARY KEY REFERENCES rooms(id));
CREATE TABLE IF NOT EXISTS chat_deleted_messages (
    seq INTEGER PRIMARY KEY REFERENCES packets(seq), digest TEXT NOT NULL
);
"""


def is_hidden(db: sqlite3.Connection, room_id: str) -> bool:
    return db.execute("SELECT 1 FROM chat_hidden_rooms WHERE room_id=?", (room_id,)).fetchone() is not None


def show_room(db: sqlite3.Connection, room_id: str) -> bool:
    return db.execute("DELETE FROM chat_hidden_rooms WHERE room_id=?", (room_id,)).rowcount != 0


def message_digest(packet: ChatPacket, *, outgoing: bool) -> str:
    # Local send retries may use a newer roster, but incoming packet retries must match it.
    content = packet.model_dump(include={"text", "attachments", "reply_to"} if outgoing else None)
    return hashlib.sha256(canonical(content)).hexdigest()


def hide_room(db: sqlite3.Connection, room_id: str, me: str) -> None:
    db.execute("INSERT INTO chat_hidden_rooms VALUES (?) ON CONFLICT DO NOTHING", (room_id,))
    rows = db.execute("SELECT seq,sender,payload FROM packets WHERE room_id=? AND visible=1", (room_id,))
    db.executemany("INSERT INTO chat_deleted_messages VALUES (?,?)", (
        (seq, message_digest(ChatPacket.model_validate_json(payload), outgoing=sender == me))
        for seq, sender, payload in rows
    ))
    db.execute("UPDATE packets SET visible=0,unread=0 WHERE room_id=? AND visible=1", (room_id,))
    TransferFiles.discard_drafts(db, room_id, me)
    for (seq,) in db.execute("""SELECT p.seq FROM packets p JOIN chat_deleted_messages d USING(seq)
                             WHERE p.room_id=? AND p.visible=0 AND p.payload<>''""", (room_id,)):
        redact_if_settled(db, seq)


def redact_if_settled(db: sqlite3.Connection, seq: int) -> None:
    # Keep the packet and its files while another device can still receive it.
    row = db.execute("""SELECT p.room_id,p.sender,p.id FROM chat_deleted_messages d JOIN packets p USING(seq)
        WHERE p.seq=? AND p.payload<>'' AND NOT EXISTS (
            SELECT 1 FROM outbox WHERE seq=p.seq AND state IN ('pending','cancelling'))""", (seq,)).fetchone()
    if row is not None:
        TransferFiles.discard_committed(db, tuple(row))
        db.execute("UPDATE packets SET payload='' WHERE seq=?", (seq,))
