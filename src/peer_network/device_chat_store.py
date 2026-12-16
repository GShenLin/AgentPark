from __future__ import annotations

import sqlite3
import time
import uuid
from contextlib import closing, contextmanager
from pathlib import Path

from src.sqlite_runtime import connect_sqlite

from .device_chat_contracts import ChatAck, ChatCancel, ChatChunk, ChatGroupSettings, ChatManifest, ChatOffer, ChatPacket, ChatSend, ChatTransfer, ChatTransferAck, Room
from .device_chat_deletions import DELETION_SCHEMA, hide_room, is_hidden, message_digest, redact_if_settled, show_room
from .device_chat_files import FILE_SCHEMA, TransferFiles
from .device_chat_metadata import METADATA_SCHEMA, ChatMetadata
from .device_chat_recalls import RECALL_SCHEMA, ChatRecalls
from .device_chat_views import ChatViews
from .device_chat_rooms import group_room, private_room
from .identity import DeviceIdentity

MAX_PENDING = 10000

SCHEMA = """
CREATE TABLE IF NOT EXISTS rooms (
    id TEXT PRIMARY KEY, scope TEXT NOT NULL, roster TEXT NOT NULL, touched INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS chat_room_names (room_id TEXT PRIMARY KEY REFERENCES rooms(id), name TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS packets (
    seq INTEGER PRIMARY KEY, room_id TEXT NOT NULL REFERENCES rooms(id),
    sender TEXT NOT NULL, id TEXT NOT NULL, payload TEXT NOT NULL, received INTEGER NOT NULL,
    visible INTEGER NOT NULL, unread INTEGER NOT NULL,
    UNIQUE(room_id, sender, id)
);
CREATE INDEX IF NOT EXISTS chat_history ON packets(room_id, visible, seq);
CREATE INDEX IF NOT EXISTS chat_unread ON packets(room_id, seq) WHERE unread=1;
CREATE TABLE IF NOT EXISTS outbox (
    seq INTEGER NOT NULL REFERENCES packets(seq), target TEXT NOT NULL, scope TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'pending', error TEXT, PRIMARY KEY(seq, target)
);
CREATE INDEX IF NOT EXISTS chat_pending ON outbox(scope, target, seq) WHERE state='pending';
CREATE INDEX IF NOT EXISTS chat_cancelling ON outbox(scope, target, seq) WHERE state='cancelling';
CREATE TABLE IF NOT EXISTS chat_progress (
    seq INTEGER NOT NULL, target TEXT NOT NULL, bytes INTEGER NOT NULL,
    PRIMARY KEY(seq,target), FOREIGN KEY(seq,target) REFERENCES outbox(seq,target)
);
"""


class ChatStore(ChatViews):
    """The message, its recipient snapshot and its outbox rows commit together."""

    def __init__(self, path: Path, identity: DeviceIdentity):
        self.path = path
        self.identity = identity
        self.me = identity.peer_id
        self.files = TransferFiles()
        self.metadata = ChatMetadata(self.connect)
        self.recalls = ChatRecalls(self)
        with self.connect() as db:
            db.executescript(SCHEMA + FILE_SCHEMA + DELETION_SCHEMA + METADATA_SCHEMA + RECALL_SCHEMA)
        with self.connect(write=True) as db:
            db.execute("DROP TABLE IF EXISTS bindings")  # Former node shortcuts; rooms and their data are independent.
            self.files.migrate_embedded_files(db)
            self.files.expire(db)
            self.metadata.restore_read_receipts(db, self.me)
        path.chmod(0o600)

    @contextmanager
    def connect(self, *, write=False):
        with closing(connect_sqlite(self.path, timeout=5.0, foreign_keys=True, row_factory=sqlite3.Row)) as db, db:
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db

    @staticmethod
    def _room(db, identifier: str) -> Room | None:
        row = db.execute("SELECT roster FROM rooms WHERE id=?", (identifier,)).fetchone()
        return Room.model_validate_json(row[0]) if row else None

    def _active_room(self, db, room_id: str) -> Room:
        room = self._room(db, room_id)
        if room is None or is_hidden(db, room_id):
            raise KeyError("Device chat not found.")
        return room

    @staticmethod
    def _save_room(db, room: Room) -> None:
        db.execute("""INSERT INTO rooms VALUES (?, ?, ?, ?) ON CONFLICT(id) DO UPDATE SET
                      roster=excluded.roster""",
                   (room.id, room.scope, room.model_dump_json(), time.time_ns() // 1_000_000))

    @staticmethod
    def _existing_matches(db, packet: ChatPacket, *, outgoing: bool = False) -> bool | None:
        row = db.execute("""SELECT p.payload,d.digest FROM packets p LEFT JOIN chat_deleted_messages d USING(seq)
                         WHERE p.room_id=? AND p.sender=? AND p.id=?""",
                         (packet.room.id, packet.sender, packet.id)).fetchone()
        if row is None:
            return None
        if row[1] is not None:
            return row[1] == message_digest(packet, outgoing=outgoing)
        existing = ChatPacket.model_validate_json(row[0])
        if outgoing:
            return (existing.text, existing.attachments, existing.reply_to) == (packet.text, packet.attachments, packet.reply_to)
        return existing == packet

    @staticmethod
    def _insert(db, packet: ChatPacket, *, unread=False, targets=()) -> None:
        now = time.time_ns() // 1_000_000
        targets = sorted(targets)
        if targets and db.execute("SELECT COUNT(*) FROM outbox WHERE state IN ('pending','cancelling')").fetchone()[0] + len(targets) > MAX_PENDING:
            raise ValueError("The device chat outbox is full.")
        cursor = db.execute("INSERT INTO packets(room_id,sender,id,payload,received,visible,unread) VALUES (?,?,?,?,?,?,?)",
                            (packet.room.id, packet.sender, packet.id, packet.model_dump_json(), now,
                             int(packet.is_message), int(unread and packet.is_message)))
        db.executemany("INSERT INTO outbox(seq,target,scope) VALUES (?,?,?)",
                       [(cursor.lastrowid, target, packet.room.scope) for target in targets])
        if packet.is_message:
            show_room(db, packet.room.id)
            db.execute("UPDATE rooms SET touched=? WHERE id=?", (now, packet.room.id))

    def open_room(self, scope: str | None, targets: list[str], admitted: set[str]) -> Room:
        if scope is None:
            raise ValueError("Connect to a device center that supports device chat to open a conversation.")
        if not targets or self.me in targets or not set(targets) <= admitted:
            raise ValueError("Choose only approved devices that support device chat.")
        with self.connect(write=True) as db:
            members = sorted([self.me, *targets])
            if len(targets) == 1:
                room = private_room(scope, members)
                if self._room(db, room.id) is None:
                    self._save_room(db, room)
                elif show_room(db, room.id):
                    db.execute("UPDATE rooms SET touched=? WHERE id=?", (time.time_ns() // 1_000_000, room.id))
            else:
                room = group_room(scope, self.identity, members)
                self._save_room(db, room)
                self._publish_roster(db, room, set(targets))
            return room

    def update_group(self, room_id: str, settings: ChatGroupSettings, scope: str | None, admitted: set[str]) -> Room:
        with self.connect(write=True) as db:
            previous = self._active_room(db, room_id)
            if previous.owner_key != self.identity.public_key:
                raise ValueError("Only the group creator can change group settings.")
            if settings.revision != previous.revision:
                raise ValueError("Group membership changed. Reopen the settings and try again.")
            targets = set(settings.peer_ids)
            if self.me in targets:
                raise ValueError("Choose only other approved devices that support device chat.")
            members = sorted({self.me, *targets})
            room = previous
            if members != previous.members:
                if scope != previous.scope:
                    raise ValueError("Connect to this group's device center to change its members.")
                if not (targets - set(previous.members)) <= admitted:
                    raise ValueError("Choose only approved devices that support device chat.")
                room = group_room(previous.scope, self.identity, members, previous)
                self._save_room(db, room)
                # Removed members also receive the signed roster, but never future messages.
                self._publish_roster(db, room, (set(previous.members) | targets) - {self.me})
            db.execute("INSERT INTO chat_room_names VALUES (?, ?) ON CONFLICT(room_id) DO UPDATE SET name=excluded.name",
                       (room.id, settings.name))
            return room

    def _publish_roster(self, db, room: Room, targets: set[str]) -> None:
        self._insert(db, ChatPacket(room=room, id=uuid.uuid4().hex, sender=self.me), targets=targets)

    def send(self, room_id: str, message: ChatSend) -> None:
        with self.connect(write=True) as db:
            room = self._active_room(db, room_id)
            if self.recalls.contains(db, (room_id, self.me, message.id)):
                raise ValueError("This message was recalled.")
            packet = ChatPacket(room=room, id=message.id, sender=self.me, text=message.text,
                                attachments=message.attachments, reply_to=message.reply_to)
            match = self._existing_matches(db, packet, outgoing=True)
            if match is not None:
                if not match:
                    raise ValueError("This message ID is already used for different content.")
                return
            if message.room_revision is not None and room.revision != message.room_revision:
                raise ValueError("Group members changed. Review the conversation before sending.")
            if self.me not in room.members:
                raise ValueError("This device is no longer a member of the chat.")
            if packet.reply_to and self._quote(db, room_id, packet.reply_to)["state"] != "available":
                raise ValueError("The quoted message is unavailable. Remove the quote before sending.")
            if packet.attachments:
                self.files.finish(db, (room.id, self.me, packet.id), ChatManifest(attachments=packet.attachments))
            self._insert(db, packet, targets=set(room.members) - {self.me})

    def upload(self, room_id: str, identifier: str, manifest: ChatManifest) -> list[int]:
        with self.connect(write=True) as db:
            room = self._active_room(db, room_id)
            if self.me not in room.members:
                raise KeyError("Device chat not found.")
            if self.recalls.contains(db, (room_id, self.me, identifier)):
                raise ValueError("This message was recalled.")
            return self.files.offer(db, (room_id, self.me, identifier), manifest)

    def upload_chunk(self, room_id: str, identifier: str, position: int, offset: int, data: bytes) -> list[int]:
        with self.connect(write=True) as db:
            self._active_room(db, room_id)
            return self.files.chunk(db, (room_id, self.me, identifier), position, offset, data)

    def cancel(self, room_id: str, identifier: str) -> None:
        with self.connect(write=True) as db:
            self._active_room(db, room_id)
            if self.files.cancel(db, (room_id, self.me, identifier)):
                return
            row = db.execute("SELECT seq FROM packets WHERE room_id=? AND sender=? AND id=?", (room_id, self.me, identifier)).fetchone()
            db.execute("UPDATE outbox SET state=CASE WHEN EXISTS (SELECT 1 FROM chat_progress p WHERE p.seq=outbox.seq "
                       "AND p.target=outbox.target) THEN 'cancelling' ELSE 'cancelled' END WHERE seq=? AND state='pending'", (row[0],))
            redact_if_settled(db, row[0])

    def _receive_error(self, db: sqlite3.Connection, room: Room, sender: str, owner: str | None, is_message: bool):
        current = self._room(db, room.id)
        if current and (room.scope != current.scope or (room.revision == current.revision and room != current)):
            return "room_conflict"
        if current and room.revision < current.revision and (
            sender not in current.members or current.admitted_at.get(sender, 1) > room.revision
        ):
            return "membership_changed"
        if self.me not in room.members and (is_message or sender != owner or current is None):
            return "membership_changed"
        return None

    def receive_transfer(self, transfer: ChatTransfer, owner: str | None, data: bytes | None = None) -> ChatTransferAck:
        key = (transfer.room.id, transfer.sender, transfer.id)
        with self.connect(write=True) as db:
            if self.recalls.contains(db, key):
                return ChatTransferAck(id=transfer.id, error="cancelled")
            manifest, state = self.files.lookup(db, key)
            if isinstance(transfer, ChatCancel):
                return ChatTransferAck(id=transfer.id, committed=not self.files.cancel(db, key))
            if state == "cancelled":
                return ChatTransferAck(id=transfer.id, error="cancelled")
            if isinstance(transfer, ChatOffer) and manifest and manifest.attachments != transfer.attachments:
                return ChatTransferAck(id=transfer.id, error="message_conflict")
            if state == "discarded":
                return ChatTransferAck(id=transfer.id, committed=True, offsets=self.files.offsets(db, key))
            if state != "committed":
                error = self._receive_error(db, transfer.room, transfer.sender, owner, True)
                if error:
                    return ChatTransferAck(id=transfer.id, error=error)
            if isinstance(transfer, ChatOffer):
                offsets = self.files.offer(db, key, ChatManifest(attachments=transfer.attachments))
            elif isinstance(transfer, ChatChunk) and data is not None:
                offsets = self.files.chunk(db, key, transfer.position, transfer.offset, data)
            else:
                raise ValueError("Invalid attachment transfer operation.")
            return ChatTransferAck(id=transfer.id, offsets=offsets, committed=state == "committed")

    def receive(self, packet: ChatPacket, owner: str | None) -> ChatAck:
        room = packet.room
        with self.connect(write=True) as db:
            if self.recalls.contains(db, (room.id, packet.sender, packet.id)):
                return ChatAck(id=packet.id, error="cancelled")
            match = self._existing_matches(db, packet)
            if match is not None:
                return ChatAck(id=packet.id, error=None if match else "message_conflict")
            current = self._room(db, room.id)
            error = self._receive_error(db, room, packet.sender, owner, packet.is_message)
            if error:
                return ChatAck(id=packet.id, error=error)
            if packet.attachments:
                key = (room.id, packet.sender, packet.id)
                if self.files.lookup(db, key)[1] == "cancelled":
                    return ChatAck(id=packet.id, error="cancelled")
                self.files.finish(db, key, ChatManifest(attachments=packet.attachments))
            if current is None or room.revision > current.revision:
                self._save_room(db, room)
            self._insert(db, packet, unread=True)
        return ChatAck(id=packet.id)

    def pending(self, scope: str) -> list[str]:
        with self.connect() as db:
            return [row[0] for row in db.execute("SELECT DISTINCT target FROM outbox WHERE scope=? AND state IN ('pending','cancelling')", (scope,))]

    def next_packet(self, scope: str, target: str) -> tuple[int, ChatPacket] | None:
        with self.connect() as db:
            row = db.execute("""SELECT p.seq, p.payload FROM outbox o JOIN packets p ON o.seq=p.seq
                WHERE o.scope=? AND o.target=? AND o.state IN ('pending','cancelling') ORDER BY o.seq LIMIT 1""", (scope, target)).fetchone()
            if row is None:
                return None
            return row[0], ChatPacket.model_validate_json(row[1])

    def begin_transfer(self, seq: int, target: str) -> str:
        with self.connect(write=True) as db:
            state = db.execute("SELECT state FROM outbox WHERE seq=? AND target=?", (seq, target)).fetchone()[0]
            if state == "pending":
                db.execute("INSERT OR IGNORE INTO chat_progress VALUES (?,?,0)", (seq, target))
            return state

    def progress(self, seq: int, target: str, sent: int | None = None) -> bool:
        with self.connect(write=True) as db:
            pending = db.execute("SELECT 1 FROM outbox WHERE seq=? AND target=? AND state='pending'", (seq, target)).fetchone()
            if pending and sent is not None:
                db.execute("UPDATE chat_progress SET bytes=? WHERE seq=? AND target=?", (sent, seq, target))
            return pending is not None

    def outgoing_chunk(self, packet: ChatPacket, position: int, offset: int) -> bytes:
        with self.connect() as db:
            if self.recalls.contains(db, (packet.room.id, self.me, packet.id)):
                raise ValueError("This message was recalled during transfer.")
            return self.files.read(db, (packet.room.id, self.me, packet.id), position, offset)

    def complete(self, seq: int, target: str, error: str | None) -> None:
        with self.connect(write=True) as db:
            state = "cancelled" if error == "cancelled" else "failed" if error else "delivered"
            db.execute("UPDATE outbox SET state=?, error=? WHERE seq=? AND target=? AND state IN ('pending','cancelling')",
                       (state, error, seq, target))
            redact_if_settled(db, seq)

    def delete_room(self, room_id: str) -> None:
        with self.connect(write=True) as db:
            if self._room(db, room_id) is None:
                raise KeyError("Device chat not found.")
            hide_room(db, room_id, self.me)
