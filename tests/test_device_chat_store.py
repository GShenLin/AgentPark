from pathlib import Path

import pytest
from cryptography.exceptions import InvalidSignature

from src.peer_network.device_chat_contracts import FILE_CHUNK, ChatChunk, ChatFile, ChatGroupSettings, ChatManifest, ChatMessageRef, ChatOffer, ChatPacket, ChatSend, ChatTargets
from src.peer_network.device_chat_rooms import verify_room
from src.peer_network.device_chat_store import ChatStore
from src.peer_network.identity import DeviceIdentity


def device(root: Path) -> ChatStore:
    identity = DeviceIdentity.load(root / "identity.json")
    return ChatStore(root / "chat.sqlite3", identity)


def test_private_room_is_shared_and_outbox_and_dedup_survive_restart(tmp_path):
    a, b = (device(tmp_path / name) for name in "ab")
    scope = "1" * 64
    room = a.open_room(scope, [b.me], {b.me})
    assert b.rooms(None)["rooms"] == []
    assert a.open_room(scope, [b.me], {b.me}) == room
    message = ChatSend(id="a" * 32, text="hello")
    a.send(room.id, message)
    with a.connect(write=True) as db:
        db.execute("CREATE TABLE bindings (entry TEXT PRIMARY KEY, room_id TEXT NOT NULL REFERENCES rooms(id))")
        db.execute("INSERT INTO bindings VALUES (?, ?)", ("old-node", room.id))
    a = device(tmp_path / "a")
    assert a.rooms(None)["rooms"][0]["room"]["id"] == room.id
    with a.connect() as db:
        assert db.execute("SELECT 1 FROM sqlite_master WHERE name='bindings'").fetchone() is None
    assert a.pending("2" * 64) == []
    assert a.pending(scope) == [b.me]
    seq, packet = a.next_packet(scope, b.me)
    assert b.receive(packet, verify_room(packet.room)).error is None
    b = device(tmp_path / "b")
    assert b.receive(packet, None).error is None
    assert b.receive(packet.model_copy(update={"text": "different"}), None).error == "message_conflict"
    assert b.rooms(None)["unread"] == 1
    assert b.open_room(scope, [a.me], {a.me}) == room
    a.send(room.id, ChatSend(id="b" * 32, text="again"))
    later = ChatPacket(room=room, id="b" * 32, text="again", sender=a.me)
    assert b.receive(later, None).error is None
    assert len(b.rooms(None)["rooms"]) == 1
    assert b.rooms(None)["rooms"][0]["latest"]["text"] == "again"
    a.send(room.id, message)
    a.complete(seq, b.me, None)
    assert a.pending(scope) == [b.me]
    assert [m["text"] for m in b.history(room.id, None)["messages"]] == ["hello", "again"]
    b.mark_read(room.id, b.history(room.id, None)["messages"][-1]["seq"])
    assert b.rooms(None)["unread"] == 0


def test_group_revisions_keep_old_delivery_targets_and_reject_removed_senders(tmp_path):
    a, b, c, d = (device(tmp_path / name) for name in "abcd")
    scope = "1" * 64
    admitted = {b.me, c.me, d.me}
    group = a.open_room(scope, [b.me, c.me], admitted)
    a.send(group.id, ChatSend(id="a" * 32, text="old"))
    updated = a.update_group(group.id, ChatGroupSettings(peer_ids=[b.me, d.me], revision=1), scope, admitted)
    a.send(group.id, ChatSend(id="b" * 32, text="new"))
    assert updated.id == group.id and updated.revision == group.revision + 1
    with pytest.raises(InvalidSignature):
        verify_room(updated.model_copy(update={"revision": 3}))
    for receiver in [b, c, d]:
        while pending := a.next_packet(scope, receiver.me):
            seq, packet = pending
            ack = receiver.receive(packet, verify_room(packet.room))
            assert ack.error is None
            a.complete(seq, receiver.me, None)
    assert [m["text"] for m in b.history(group.id, None)["messages"]] == ["old", "new"]
    assert [m["text"] for m in c.history(group.id, None)["messages"]] == ["old"]
    assert [m["text"] for m in d.history(group.id, None)["messages"]] == ["new"]
    with pytest.raises(ValueError, match="no longer a member"):
        c.send(group.id, ChatSend(id="c" * 32, text="removed"))
    old_sender = ChatPacket(room=group, id="d" * 32, sender=c.me, text="stale sender")
    assert b.receive(old_sender, a.me).error == "membership_changed"
    rejoined = a.update_group(group.id, ChatGroupSettings(peer_ids=[b.me, c.me], revision=2), scope, admitted)
    b.receive(ChatPacket(room=rejoined, id="e" * 32, sender=a.me), a.me)
    assert b.receive(old_sender, a.me).error == "membership_changed"
    assert a.open_room(scope, [b.me], admitted).id != group.id
    resulting = a.update_group(group.id, ChatGroupSettings(peer_ids=[b.me], revision=3, name="Project"), scope, admitted)
    assert resulting.id == group.id and resulting.owner_key and len(resulting.members) == 2
    assert a.history(group.id, None)["room"]["name"] == "Project"
    with pytest.raises(ValueError, match="membership changed"):
        a.update_group(group.id, ChatGroupSettings(peer_ids=[b.me, c.me], revision=3), scope, admitted)
    with pytest.raises(ValueError, match="Only the group creator"):
        b.update_group(group.id, ChatGroupSettings(peer_ids=[a.me], revision=3), scope, {a.me})
    assert len(a.history(group.id, None)["messages"]) == 2


def test_target_validation(tmp_path):
    a, b = (device(tmp_path / name) for name in "ab")
    with pytest.raises(ValueError, match="distinct"):
        ChatTargets(peer_ids=[b.me, b.me])
    with pytest.raises(ValueError, match="approved devices"):
        a.open_room("1" * 64, [b.me], set())
    with pytest.raises(ValueError, match="approved devices"):
        a.open_room("1" * 64, [a.me], {a.me})


def test_quoted_reply_resolves_only_from_history_in_the_same_room(tmp_path):
    a, b, c = (device(tmp_path / name) for name in "abc")
    scope = "1" * 64
    room = a.open_room(scope, [b.me], {b.me})
    source = ChatPacket(room=room, id="a" * 32, sender=b.me, text="原消息")
    assert "reply_to" not in source.model_dump()
    a.receive(source, None)
    reference = ChatMessageRef(sender=b.me, id=source.id)
    reply = ChatSend(id="b" * 32, text="收到", reply_to=reference)

    other = a.open_room(scope, [c.me], {c.me})
    with pytest.raises(ValueError, match="quoted message is unavailable"):
        a.send(other.id, reply)
    a.send(room.id, reply)
    with pytest.raises(ValueError, match="different content"):
        a.send(room.id, reply.model_copy(update={"reply_to": None}))

    _, packet = a.next_packet(scope, b.me)
    wire = packet.model_dump_json()
    assert "原消息" not in wire
    assert b.receive(ChatPacket.model_validate_json(wire), None).error is None
    assert b.history(room.id, None)["messages"][0]["quote"] == {"state": "unavailable"}
    b.send(room.id, ChatSend(id=source.id, text=source.text))
    assert b.history(room.id, None)["messages"][0]["quote"] == {
        "state": "available", "text": "原消息", "attachments": 0,
    }


def test_partial_receive_reports_persisted_offset_after_restart(tmp_path):
    a, b = (device(tmp_path / name) for name in "ab")
    room = a.open_room("1" * 64, [b.me], {b.me})
    manifest = [ChatFile(name="report.bin", size=FILE_CHUNK + 3)]
    envelope = {"room": room, "sender": a.me, "id": "9" * 32}
    offer = ChatOffer(**envelope, attachments=manifest)
    assert b.receive_transfer(offer, None).offsets == [0]
    head = ChatChunk(**envelope, position=0, offset=0, data="AAAA")
    assert b.receive_transfer(head, None, b"x" * FILE_CHUNK).offsets == [FILE_CHUNK]
    b = device(tmp_path / "b")
    assert b.receive_transfer(offer, None).offsets == [FILE_CHUNK]
    assert b.rooms(None)["rooms"] == []
    packet = ChatPacket(**envelope, attachments=manifest)
    with pytest.raises(ValueError, match="not been fully transferred"):
        b.receive(packet, None)
    tail = ChatChunk(**envelope, position=0, offset=FILE_CHUNK, data="YWJj")
    assert b.receive_transfer(tail, None, b"abc").offsets == [FILE_CHUNK + 3]
    assert b.receive(packet, None).error is None
    assert b.receive(packet, None).error is None
    assert b.rooms(None)["unread"] == 1


def test_embedded_attachments_migrate_without_discarding_pending_delivery(tmp_path):
    a, b = (device(tmp_path / name) for name in "ab")
    scope = "1" * 64
    room = a.open_room(scope, [b.me], {b.me})
    a.send(room.id, ChatSend(id="8" * 32, text="old attachment"))
    seq, _ = a.next_packet(scope, b.me)
    content = b"%PDF" + b"x" * FILE_CHUNK
    with a.connect(write=True) as db:
        db.execute("CREATE TABLE chat_files (seq,position,name,content,sha256,preview_type,PRIMARY KEY(seq,position))")
        db.execute("INSERT INTO chat_files VALUES (?,0,?,?,'','')", (seq, "旧文件.pdf", content))
    a = device(tmp_path / "a")
    same_seq, packet = a.next_packet(scope, b.me)
    assert seq == same_seq
    assert packet.attachments == [ChatFile(name="旧文件.pdf", size=len(content))]
    key, _, _ = a.attachment(room.id, seq, 0)
    assert a.attachment_chunk(key, 0, 0) + a.attachment_chunk(key, 0, FILE_CHUNK) == content
    with a.connect() as db:
        assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='chat_files'").fetchone()


def test_delete_private_room_clears_history_without_losing_retries_or_queued_delivery(tmp_path):
    a, b, c = (device(tmp_path / name) for name in "abc")
    scope = "1" * 64
    room = a.open_room(scope, [b.me], {b.me})
    other = b.open_room(scope, [c.me], {c.me})
    b.receive(ChatPacket(room=other, id="b" * 32, text="other chat", sender=c.me), None)
    attached = ChatSend(id="c" * 32, text="old", attachments=[ChatFile(name="file.bin", size=3)])
    manifest = ChatManifest(attachments=attached.attachments)
    a.upload(room.id, attached.id, manifest)
    a.upload_chunk(room.id, attached.id, 0, 0, b"old")
    a.send(room.id, attached)
    a.upload(room.id, "d" * 32, manifest)
    a.upload_chunk(room.id, "d" * 32, 0, 0, b"tmp")
    seq, packet = a.next_packet(scope, b.me)
    key = (room.id, a.me, packet.id)
    offer = ChatOffer(room=room, sender=a.me, id=packet.id, attachments=packet.attachments)
    chunk = ChatChunk(room=room, sender=a.me, id=packet.id, position=0, offset=0, data="b2xk")

    a.delete_room(room.id)
    assert a.rooms(None)["rooms"] == []
    with pytest.raises(KeyError):
        a.history(room.id, None)
    with pytest.raises(KeyError):
        a.attachment(room.id, seq, 0)
    with pytest.raises(KeyError):
        a.attachment_chunk((room.id, a.me, "d" * 32), 0, 0)
    a = device(tmp_path / "a")
    assert a.next_packet(scope, b.me) == (seq, packet)
    assert a.outgoing_chunk(packet, 0, 0) == b"old"
    assert b.receive_transfer(offer, None).offsets == [0]
    assert b.receive_transfer(chunk, None, b"old").offsets == [3]
    assert b.receive(packet, None).error is None
    assert b.unread() == 2

    b.delete_room(room.id)
    b.delete_room(room.id)
    b = device(tmp_path / "b")
    assert b.unread() == 1
    assert [item["room"]["id"] for item in b.rooms(None)["rooms"]] == [other.id]
    with pytest.raises(KeyError):
        b.attachment_chunk(key, 0, 0)
    retry = b.receive_transfer(offer, None)
    assert retry.committed and retry.offsets == [3]
    assert b.receive(packet, None).error is None
    assert b.receive(packet.model_copy(update={"text": "conflicting"}), None).error == "message_conflict"
    assert len(b.rooms(None)["rooms"]) == 1

    a.complete(seq, b.me, None)
    with pytest.raises(KeyError):
        a.attachment_chunk(key, 0, 0)
    assert a.open_room(scope, [b.me], {b.me}) == room
    a.send(room.id, attached)  # A retried local send must not restore an old message.
    assert a.history(room.id, None)["messages"] == []
    assert a.next_packet(scope, b.me) is None
    a.send(room.id, ChatSend(id="e" * 32, text="new"))
    _, latest = a.next_packet(scope, b.me)
    assert b.receive(latest, None).error is None
    assert [message["text"] for message in b.history(room.id, None)["messages"]] == ["new"]
    assert b.unread() == 2


def test_delete_group_keeps_membership_rules_and_does_not_reopen_on_roster_update(tmp_path):
    a, b, c = (device(tmp_path / name) for name in "abc")
    scope = "1" * 64
    group = a.open_room(scope, [b.me, c.me], {b.me, c.me})
    assert b.receive(ChatPacket(room=group, id="a" * 32, text="before", sender=a.me), a.me).error is None
    b.delete_room(group.id)
    updated = a.update_group(group.id, ChatGroupSettings(peer_ids=[b.me], revision=1), scope, {b.me})
    assert b.receive(ChatPacket(room=updated, id="b" * 32, sender=a.me), a.me).error is None
    assert b.rooms(None)["rooms"] == []
    assert b.receive(ChatPacket(room=group, id="c" * 32, sender=c.me, text="stale"), a.me).error == "membership_changed"
    assert b.receive(ChatPacket(room=updated, id="d" * 32, sender=a.me, text="after"), a.me).error is None
    result = b.history(group.id, None)
    assert result["room"]["revision"] == updated.revision
    assert [message["text"] for message in result["messages"]] == ["after"]
