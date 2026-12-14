import asyncio
from types import SimpleNamespace

import pytest

from src.peer_network.device_chat import DeviceChat
from src.peer_network.device_chat_contracts import (
    ChatChunk, ChatDevice, ChatFile, ChatGroupSettings, ChatManifest, ChatOffer,
    ChatPacket, ChatReadReceipt, ChatRecall, ChatSend,
)
from src.peer_network.device_chat_store import ChatStore
from src.peer_network.identity import DeviceIdentity


def device(root):
    return ChatStore(root / "chat.sqlite3", DeviceIdentity.load(root / "identity.json"))


def test_recall_persists_original_targets_and_cannot_be_undone_by_late_ack(tmp_path):
    a, b, c, d = [device(tmp_path / name) for name in "abcd"]
    room = a.open_room("1" * 64, [b.me, c.me], {b.me, c.me, d.me})
    roster_seq, roster = a.next_packet(room.scope, b.me)
    assert b.receive(roster, a.me).error is None
    a.complete(roster_seq, b.me, None)
    message = ChatSend(id="a" * 32, text="private content")
    a.send(room.id, message)
    seq, packet = a.next_packet(room.scope, b.me)
    assert b.receive(packet, a.me).error is None
    a.complete(seq, b.me, None)
    a.update_group(room.id, ChatGroupSettings(peer_ids=[b.me, d.me], revision=1), room.scope, {b.me, c.me, d.me})
    a.recalls.request(room.id, message.id)
    a.recalls.request(room.id, message.id)
    a = device(tmp_path / "a")
    assert set(a.recalls.targets(room.scope)) == {b.me, c.me}
    recall = a.recalls.next(room.scope, b.me)
    assert recall.room == room
    assert b.recalls.receive(recall).error is None
    assert b.recalls.receive(recall).error is None
    assert b.unread() == 0
    saved = b.history(room.id, None)["messages"][0]
    assert saved["recalled"] and saved["text"] is None and not saved["attachments"]
    assert b.rooms(None)["rooms"][0]["latest"]["recalled"]
    assert b.receive(packet, a.me).error == "cancelled"
    a.complete(seq, b.me, None)  # An acknowledgement already in flight must not restore delivery state.
    a.metadata.accept_receipt(b.me, a.me, ChatReadReceipt(scope=room.scope, room_id=room.id, messages=[message.id]))
    a.recalls.complete(recall, b.me)
    own = a.history(room.id, None)["messages"][0]
    assert own["recall_pending"] == 1
    assert all(item["state"] == "recalled" for item in own["deliveries"])
    assert a.history(room.id, None)["recall_version"] == 2
    with pytest.raises(ValueError, match="recalled"):
        a.send(room.id, message)


def test_recall_before_message_removes_partial_files_and_blocks_replays(tmp_path):
    a, b = [device(tmp_path / name) for name in "ab"]
    room = a.open_room("1" * 64, [b.me], {b.me})
    envelope = dict(room=room, sender=a.me, id="a" * 32)
    files = [ChatFile(name="secret.txt", size=3)]
    offer = ChatOffer(**envelope, attachments=files)
    chunk = ChatChunk(**envelope, position=0, offset=0, data="YWJj")
    assert b.receive_transfer(offer, None).error is None
    assert b.receive_transfer(chunk, None, b"abc").error is None
    assert b.recalls.receive(ChatRecall(**envelope)).error is None
    b = device(tmp_path / "b")
    assert b.rooms(None)["rooms"] == []
    assert b.receive_transfer(offer, None).error == "cancelled"
    assert b.receive_transfer(chunk, None, b"abc").error == "cancelled"
    assert b.receive(ChatPacket(**envelope, text="late"), None).error == "cancelled"
    with b.connect() as db:
        assert db.execute("SELECT COUNT(*) FROM chat_transfer_chunks").fetchone()[0] == 0


def test_recall_cleans_committed_files_read_receipts_and_preserves_local_deletion(tmp_path):
    a, b = [device(tmp_path / name) for name in "ab"]
    room = a.open_room("1" * 64, [b.me], {b.me})
    message = ChatSend(id="a" * 32, text="secret", attachments=[ChatFile(name="secret.txt", size=3)])
    a.upload(room.id, message.id, ChatManifest(attachments=message.attachments))
    a.upload_chunk(room.id, message.id, 0, 0, b"abc")
    a.send(room.id, message)
    seq, packet = a.next_packet(room.scope, b.me)
    envelope = dict(room=room, sender=a.me, id=message.id)
    b.receive_transfer(ChatOffer(**envelope, attachments=message.attachments), None)
    b.receive_transfer(ChatChunk(**envelope, position=0, offset=0, data="YWJj"), None, b"abc")
    b.receive(packet, None)
    incoming = b.history(room.id, None)["messages"][0]["seq"]
    b.mark_read(room.id, incoming)
    assert b.metadata.receipt_targets(room.scope) == {a.me}
    with pytest.raises(KeyError):
        b.recalls.request(room.id, message.id)
    a.recalls.request(room.id, message.id)
    recall = a.recalls.next(room.scope, b.me)
    b.recalls.receive(recall)
    assert not b.metadata.receipt_targets(room.scope)
    for store, number in [(a, seq), (b, incoming)]:
        with pytest.raises(KeyError):
            store.attachment(room.id, number, 0)
        with store.connect() as db:
            assert db.execute("SELECT COUNT(*) FROM chat_transfer_chunks").fetchone()[0] == 0
    # A new incoming message is locally deleted before its remote recall arrives.
    later = ChatPacket(room=room, sender=a.me, id="b" * 32, text="hidden")
    b.receive(later, None)
    b.delete_room(room.id)
    b.recalls.receive(ChatRecall(room=room, sender=a.me, id=later.id))
    assert b.rooms(None)["rooms"] == []
    b.open_room(room.scope, [a.me], {a.me})
    assert b.history(room.id, None)["messages"] == []
    a.delete_room(room.id)
    assert a.recalls.next(room.scope, b.me) == recall


def test_recall_network_authentication_and_operation_exclusivity(tmp_path):
    async def scenario():
        a, b, c = [device(tmp_path / name) for name in "abc"]
        room = a.open_room("1" * 64, [b.me], {b.me})
        chat = DeviceChat(SimpleNamespace(identity=b.identity, coordinator_connected=True), b.path)
        chat.scope = room.scope
        chat.devices = {s.me: ChatDevice(peer_id=s.me, name="peer", online=True) for s in [a, c]}
        recall = ChatRecall(room=room, sender=a.me, id="a" * 32)
        with pytest.raises(PermissionError):
            await chat.accept(c.me, None, recall=recall)
        with pytest.raises(PermissionError):
            await chat.accept(a.me, None, recall=recall.model_copy(update={"room": room.model_copy(update={"scope": "2" * 64})}))
        with pytest.raises(ValueError, match="exactly one"):
            await chat.accept(a.me, ChatPacket(room=room, sender=a.me, id=recall.id, text="hello"), recall=recall)
        assert (await chat.accept(a.me, None, recall=recall))["error"] is None

    asyncio.run(scenario())


def test_removed_member_can_recall_own_message(tmp_path):
    a, b, c = [device(tmp_path / name) for name in "abc"]
    room = a.open_room("1" * 64, [b.me, c.me], {b.me, c.me})
    seq, roster = a.next_packet(room.scope, b.me)
    b.receive(roster, a.me)
    a.complete(seq, b.me, None)
    b.send(room.id, ChatSend(id="a" * 32, text="before leaving"))
    seq, packet = b.next_packet(room.scope, a.me)
    a.receive(packet, b.me)
    b.complete(seq, a.me, None)
    a.update_group(room.id, ChatGroupSettings(peer_ids=[c.me], revision=1), room.scope, {b.me, c.me})
    _, updated = a.next_packet(room.scope, b.me)
    assert b.receive(updated, a.me).error is None
    b.recalls.request(room.id, packet.id)
    recall = b.recalls.next(room.scope, a.me)
    assert recall.room == room
    assert a.recalls.receive(recall).error is None
    assert a.history(room.id, None)["messages"][0]["recalled"]


def test_recall_during_attachment_chunk_delivery(tmp_path):
    async def scenario():
        a, b = [device(tmp_path / name) for name in "ab"]
        room = a.open_room("1" * 64, [b.me], {b.me})
        message = ChatSend(id="a" * 32, text="secret", attachments=[ChatFile(name="secret.txt", size=3)])
        a.upload(room.id, message.id, ChatManifest(attachments=message.attachments))
        a.upload_chunk(room.id, message.id, 0, 0, b"abc")
        a.send(room.id, message)
        chat = DeviceChat(SimpleNamespace(identity=a.identity, coordinator_connected=True), a.path)
        chat.scope = room.scope
        chat.devices = {b.me: ChatDevice(peer_id=b.me, name="peer", online=True)}
        operations = []

        async def call(request):
            if request.chat_transfer is not None:
                transfer = request.chat_transfer
                operations.append(transfer.kind)
                if isinstance(transfer, ChatChunk):
                    # The bytes have left the sender when recall is requested.
                    a.recalls.request(room.id, message.id)
                return b.receive_transfer(transfer, None, b"abc" if isinstance(transfer, ChatChunk) else None).model_dump()
            assert request.chat_recall is not None
            operations.append("recall")
            return b.recalls.receive(request.chat_recall).model_dump()

        async def channel(scope, target):
            return SimpleNamespace(call=call)

        chat.delivery_channel = channel
        await chat.deliver(room.scope, b.me)
        assert operations == ["offer", "chunk", "cancel", "recall"]
        assert not a.recalls.targets(room.scope)
        assert b.rooms(None)["rooms"] == []
        assert a.history(room.id, None)["messages"][0]["recalled"]
        with b.connect() as db:
            assert db.execute("SELECT COUNT(*) FROM chat_transfer_chunks").fetchone()[0] == 0

    asyncio.run(scenario())
