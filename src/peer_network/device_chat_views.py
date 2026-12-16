from __future__ import annotations

from .device_chat_contracts import ChatFile, ChatMessageRef, ChatPacket, Room
from .device_chat_files import KEY

PAGE = 50
QUOTE_LENGTH = 240


class ChatViews:
    """Read models shared by the local chat API."""

    def room_view(self, room: Room, name: str = "") -> dict:
        return {**room.model_dump(), "name": name, "can_manage": room.owner_key == self.identity.public_key}

    def rooms(self, before: str | None, unread_rooms: bool = False) -> dict:
        with self.connect() as db:
            rows = db.execute("""SELECT r.id,r.roster,n.name,p.payload,p.received,p.sender,p.id AS message_id,
                 (SELECT COUNT(*) FROM packets u WHERE u.room_id=r.id AND unread=1) AS unread
                 FROM rooms r LEFT JOIN chat_room_names n ON n.room_id=r.id
                 LEFT JOIN packets p ON p.seq=(SELECT seq FROM packets WHERE room_id=r.id AND visible=1 ORDER BY seq DESC LIMIT 1)
                 WHERE NOT EXISTS (SELECT 1 FROM chat_hidden_rooms h WHERE h.room_id=r.id)
                   AND (? IS NULL OR (r.touched, r.id) < (SELECT touched,id FROM rooms WHERE id=?))
                 ORDER BY r.touched DESC, r.id DESC LIMIT ?""", (before, before, PAGE + 1)).fetchall()
            items = []
            for row in rows[:PAGE]:
                packet = ChatPacket.model_validate_json(row["payload"]) if row["payload"] else None
                latest = {"text": packet.text[:160] if packet.text else None, "attachments": len(packet.attachments),
                          "received": row["received"],
                          "recalled": self.recalls.contains(db, (row["id"], row["sender"], row["message_id"]))} if packet else None
                items.append({"room": self.room_view(Room.model_validate_json(row["roster"]), row["name"] or ""),
                              "unread": row["unread"], "latest": latest})
            return {"rooms": items, **self._activity(db, unread_rooms),
                    "next_before": rows[PAGE-1]["id"] if len(rows) > PAGE else None}

    @staticmethod
    def _unread(db) -> int:
        return db.execute("SELECT COUNT(*) FROM packets WHERE unread=1").fetchone()[0]

    def unread(self) -> int:
        with self.connect() as db:
            return self._unread(db)

    def _activity(self, db, unread_rooms: bool) -> dict:
        last_received = db.execute("SELECT MAX(seq) FROM packets WHERE visible=1 AND sender!=?", (self.me,)).fetchone()[0]
        result = {"unread": self._unread(db), "latest_received": last_received or 0}
        if unread_rooms:
            rows = db.execute("""SELECT room_id, COUNT(*), MAX(seq) FROM packets
                                 WHERE unread=1 AND visible=1 GROUP BY room_id""")
            result["unread_rooms"] = [{"id": room, "count": count, "latest": seq} for room, count, seq in rows]
        return result

    def activity(self, unread_rooms: bool = False) -> dict:
        with self.connect() as db:
            return self._activity(db, unread_rooms)

    def _quote(self, db, room_id: str, reference: ChatMessageRef) -> dict:
        key = (room_id, reference.sender, reference.id)
        if self.recalls.contains(db, key):
            return {"state": "recalled"}
        row = db.execute("SELECT payload FROM packets WHERE room_id=? AND sender=? AND id=? AND visible=1", key).fetchone()
        if row is None:
            return {"state": "unavailable"}
        original = ChatPacket.model_validate_json(row[0])
        text = original.text
        if text is not None and len(text) > QUOTE_LENGTH:
            text = text[:QUOTE_LENGTH] + "…"
        return {"state": "available", "text": text, "attachments": len(original.attachments)}

    def history(self, room_id: str, before: int | None) -> dict:
        with self.connect() as db:
            room = self._active_room(db, room_id)
            rows = db.execute("""SELECT * FROM packets WHERE room_id=? AND visible=1 AND seq<?
                              ORDER BY seq DESC LIMIT ?""", (room_id, before or 2**63-1, PAGE + 1)).fetchall()
            messages = []
            for row in reversed(rows[:PAGE]):
                packet = ChatPacket.model_validate_json(row["payload"])
                deliveries = [dict(entry) for entry in db.execute(
                    "SELECT target,state,error FROM outbox WHERE seq=? ORDER BY target", (row["seq"],))]
                if packet.attachments:
                    progress = dict(db.execute("SELECT target,bytes FROM chat_progress WHERE seq=?", (row["seq"],)).fetchall())
                    for delivery in deliveries:
                        delivery["bytes_sent"] = progress.get(delivery["target"], 0)
                key = (room_id, packet.sender, packet.id)
                files = [{"position": item[0], "name": file.name, "size": file.size, "preview_type": item[1]}
                         for item, file in zip(db.execute(f"SELECT position,preview_type FROM chat_transfer_files WHERE {KEY} ORDER BY position", key),
                                               packet.attachments, strict=True)]
                messages.append({"seq": row["seq"], "id": packet.id, "sender": packet.sender,
                                 "recalled": self.recalls.contains(db, key), "recall_pending": self.recalls.pending(db, key),
                                 "text": packet.text, "received": row["received"], "deliveries": deliveries, "attachments": files})
                if packet.reply_to:
                    messages[-1].update(reply_to=packet.reply_to.model_dump(), quote=self._quote(db, room_id, packet.reply_to))
            name = db.execute("SELECT name FROM chat_room_names WHERE room_id=?", (room_id,)).fetchone()
            return {"room": self.room_view(room, name[0] if name else ""), "messages": messages,
                    "recall_version": self.recalls.version(db, room_id),
                    "next_before": rows[PAGE-1]["seq"] if len(rows) > PAGE else None}

    def attachment(self, room_id: str, seq: int, position: int) -> tuple[tuple[str, str, str], ChatFile, str | None]:
        with self.connect() as db:
            row = db.execute("SELECT payload FROM packets WHERE room_id=? AND seq=? AND visible=1", (room_id, seq)).fetchone()
            packet = ChatPacket.model_validate_json(row[0]) if row else None
            if packet is None or not 0 <= position < len(packet.attachments):
                raise KeyError("Device chat attachment not found.")
            key = (room_id, packet.sender, packet.id)
            preview = db.execute(f"SELECT preview_type FROM chat_transfer_files WHERE {KEY} AND position=?", (*key, position)).fetchone()[0]
            return key, packet.attachments[position], preview

    def attachment_chunk(self, key: tuple[str, str, str], position: int, offset: int) -> bytes:
        with self.connect() as db:
            return self.files.read(db, key, position, offset)

    def mark_read(self, room_id: str, through: int) -> None:
        self.metadata.mark_read(room_id, through)
