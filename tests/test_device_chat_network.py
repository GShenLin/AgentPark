import asyncio
import socket
import time
from datetime import datetime
from types import SimpleNamespace

import pytest
import uvicorn

from src.peer_network.contracts import NetworkSettings, PeerCall, PeerGrant
from src.peer_network.delivery import DeliveryJournal
from src.peer_network.connections import Link, PeerConnections
from src.peer_network.device_chat import DeviceChat
from src.peer_network.device_chat_contracts import (
    FILE_CHUNK, QUOTED_REPLIES, ChatChunk, ChatDevice, ChatFile, ChatManifest, ChatMessageRef, ChatPacket, ChatSend, ChatTargets,
)
from src.peer_network.enrollment import Admission, DeviceAdmissions
from src.peer_network.identity import DeviceIdentity
from src.peer_network.service import PeerNetworkService
from src.peer_network.pairing import PairBook
from src.peer_network.signaling import create_signaling_app
from src.public_gateway.usage_stats import PublicGatewayUsageStore
from src.web_backend.device_gateway_billing import workspace_device_billing
from src.web_backend.peer_operations import PeerOperations


async def wait_for(predicate):
    async with asyncio.timeout(20):
        while not predicate():
            await asyncio.sleep(.05)


def test_old_receipt_capability_is_probed_again_when_the_peer_reconnects(tmp_path):
    async def scenario():
        peer = "a" * 64
        identity = DeviceIdentity.load(tmp_path / "identity.json")
        service = SimpleNamespace(identity=identity, coordinator_connected=True)
        chat = DeviceChat(service, tmp_path / "device-chat.sqlite3")
        chat.scope = "b" * 64
        chat.devices[peer] = ChatDevice(peer_id=peer, name="Upgraded device", online=True)

        async def old_probe(call):
            assert call.operation == "device_chat" and call.chat_read_receipt is None
            raise RuntimeError("Expected exactly one device chat operation.")

        async def upgraded_probe(call):
            assert call.operation == "device_chat" and call.chat_read_receipt is None
            return {"avatar": "fox"}

        old = SimpleNamespace(call=old_probe, closed=False)
        await chat.fetch_profile(old, peer)
        assert chat.legacy(peer)
        chat.request_profiles([peer])
        assert peer not in chat.profile_requests

        old.closed = True
        assert not chat.legacy(peer)
        chat.request_profiles([peer])
        assert peer in chat.profile_requests
        await chat.fetch_profile(SimpleNamespace(call=upgraded_probe, closed=False), peer)
        assert not chat.legacy(peer)
        assert chat.store.metadata.avatar(peer) == "fox"

    asyncio.run(scenario())


def test_unsupported_quoted_reply_does_not_block_ordinary_messages(tmp_path):
    async def scenario():
        peer = "a" * 64
        scope = "b" * 64
        identity = DeviceIdentity.load(tmp_path / "identity.json")
        service = SimpleNamespace(identity=identity, coordinator_connected=True)
        chat = DeviceChat(service, tmp_path / "device-chat.sqlite3")
        chat.scope = scope
        chat.devices[peer] = ChatDevice(peer_id=peer, name="Older device", online=True)
        room = chat.store.open_room(scope, [peer], {peer})
        original = ChatPacket(room=room, id="1" * 32, sender=peer, text="question")
        chat.store.receive(original, None)
        chat.store.send(room.id, ChatSend(id="2" * 32, text="quoted reply", reply_to=ChatMessageRef(sender=peer, id=original.id)))
        chat.store.send(room.id, ChatSend(id="3" * 32, text="ordinary message"))

        async def call(request):
            if request.text == QUOTED_REPLIES:
                return {"avatar": "fox"}
            assert request.chat.text == "ordinary message" and "reply_to" not in request.chat.model_dump()
            return {"id": request.chat.id}

        async def connect(*_):
            return SimpleNamespace(call=call)

        chat.delivery_channel = connect
        await chat.deliver(scope, peer)
        _, reply, ordinary = chat.store.history(room.id, None)["messages"]
        assert reply["deliveries"] == [{"target": peer, "state": "failed", "error": "reply_unsupported"}]
        assert ordinary["deliveries"] == [{"target": peer, "state": "delivered", "error": None}]

    asyncio.run(scenario())


def test_chat_responder_waits_for_the_new_offer_instead_of_reusing_a_failed_link():
    async def scenario():
        peer = "a" * 64
        signals = []
        closed = asyncio.Event()
        service = SimpleNamespace(socket=object(), paired=lambda candidate: candidate == peer, identity=SimpleNamespace(peer_id="b" * 64),
            store=SimpleNamespace(grants={}, lan_devices={}),
            remote=SimpleNamespace(allows_connection=lambda _: False, on_link_closed=lambda *_: None),
            chat=SimpleNamespace(allows_connection=lambda candidate: candidate == peer))
        connections = PeerConnections(service)

        async def signal(kind, target, session_id, *, coordinator):
            signals.append((kind, target))
            assert coordinator is service.socket
            assert target not in connections.links

        async def close():
            closed.set()

        service.send_signal = signal
        connections.links[peer] = Link("stale", SimpleNamespace(connectionState="failed", close=close), time.monotonic())
        await connections.connect(peer)
        assert closed.is_set() and signals == [("connect", peer)]
        awaited = asyncio.create_task(connections.wait_connected(peer, timeout=1))
        await asyncio.sleep(0)
        assert not awaited.done()
        ready = asyncio.Event()
        ready.set()
        fresh = Link("new", SimpleNamespace(connectionState="connected"), time.monotonic(),
                     SimpleNamespace(ready=ready, closed=False))
        connections.links[peer] = fresh
        connections.changed.set()
        assert await awaited is fresh

    asyncio.run(scenario())


def test_coordinator_device_billing_uses_the_chat_directory_and_requires_consent(tmp_path):
    pytest.importorskip("aiortc")

    async def scenario():
        admissions = DeviceAdmissions(tmp_path / "admissions.json")
        pairs = PairBook(None)

        def endpoint(name):
            root = tmp_path / name
            usage = PublicGatewayUsageStore(str(root))
            core = SimpleNamespace(public_gateway_api=SimpleNamespace(service=SimpleNamespace(usage_store=usage)))
            service = PeerNetworkService(root, PeerOperations(core, DeliveryJournal(root / "receipts.sqlite3")), device_chat=True)
            identity = service.identity.peer_id
            admissions.records[identity] = Admission(peer_id=identity, name=name, state="approved", requested_at=0,
                                                     last_seen=0, chat_supported=True)
            return service, usage

        a, a_usage = endpoint("Desk")
        b, b_usage = endpoint("Laptop")
        offline_id = "f" * 64
        pairs.admin(a.identity.peer_id, b.identity.peer_id, True)
        pairs.admin(a.identity.peer_id, offline_id, True)
        admissions.records[offline_id] = Admission(peer_id=offline_id, name="Offline", state="approved", requested_at=0,
                                                   last_seen=0, chat_supported=True)
        for day, usage in enumerate((a_usage, b_usage), start=1):
            usage.record_completed(request_id=f"request-{day}", client_ip="127.0.0.1", model_id="gpt-test",
                                   protocol="responses", usage={"total_tokens": day * 20}, source="agent_node",
                                   account_provider="openai", account_id="shared", task_id=f"task-{day}",
                                   recorded_at=datetime(2024, 2, day, 12))

        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            server = uvicorn.Server(uvicorn.Config(create_signaling_app(admissions=admissions, pairs=pairs, trusted_device_chat=True), log_level="error"))
            serving = asyncio.create_task(server.serve(sockets=[sock]))
            settings = NetworkSettings(enabled=True, signaling_url=f"ws://127.0.0.1:{sock.getsockname()[1]}/connect", portal_board=False)
            a_id, b_id = a.identity.peer_id, b.identity.peer_id
            try:
                await wait_for(lambda: server.started)
                await asyncio.gather(a.configure(settings.model_copy(update={"display_name": "Desk"})),
                                     b.configure(settings.model_copy(update={"display_name": "Laptop"})))
                await wait_for(lambda: a.chat.allows_connection(b_id) and b.chat.allows_connection(a_id))
                first = await workspace_device_billing(a_usage, a, "2024-02")
                assert {row["name"]: row["reason"] for row in first["unavailableDevices"]} == {
                    "Laptop": "permission_required", "Offline": "offline",
                }
                assert [row["totalTokens"] for row in first["records"]] == [20]

                await b.grant(PeerGrant(peer_id=a_id, name="Desk", share_billing=True))
                combined = await workspace_device_billing(a_usage, a, "2024-02")
                assert not a.store.lan_devices and not b.store.lan_devices
                assert not a.connections.links[b_id].lan
                assert [(row["workspaceId"], row["deviceName"]) for row in combined["accounts"]] == [(a_id, "Desk"), (b_id, "Laptop")]
                assert [(row["date"], row["accountId"], row["providerAccountId"], row["totalTokens"]) for row in combined["records"]] == [
                    ("2024-02-01", f"device:{a_id}", "account:openai:shared", 20),
                    ("2024-02-02", f"device:{b_id}", "account:openai:shared", 40),
                ]
                detail = await workspace_device_billing(a_usage, a, None, task_day=datetime(2024, 2, 2).date())
                assert [(row["date"], row["accountId"], row["taskId"]) for row in detail["records"]] == [
                    ("2024-02-02", f"device:{b_id}", f"{b_id}/agent:task-2"),
                ]
                await b.grant(PeerGrant(peer_id=a_id, name="Desk"))
                revoked = await workspace_device_billing(a_usage, a, "2024-02")
                assert len(revoked["records"]) == 1
                assert any(row["id"] == b_id and row["reason"] == "permission_required" for row in revoked["unavailableDevices"])
            finally:
                await asyncio.gather(a.stop(), b.stop())
                server.should_exit = True
                await asyncio.wait_for(serving, 10)

    asyncio.run(scenario())


def test_linked_device_chat_fanout_restart_and_reply_without_node(tmp_path, monkeypatch):
    pytest.importorskip("aiortc")

    async def scenario():
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        admissions = DeviceAdmissions(tmp_path / "admissions.json")
        pairs = PairBook(None)

        async def reject_dispatch(*_):
            pytest.fail("Chat must not enter an Agent or Board dispatcher")

        def endpoint(name):
            return PeerNetworkService(tmp_path / name, reject_dispatch, device_chat=True)

        a, b, c = [endpoint(name) for name in "ABC"]
        for first, second in [(a, b), (a, c), (b, c)]:
            pairs.admin(first.identity.peer_id, second.identity.peer_id, True)
        for name, service in zip("ABC", (a, b, c)):
            identity = service.identity.peer_id
            admissions.records[identity] = Admission(peer_id=identity, name=name, state="approved", requested_at=0,
                                                     last_seen=0)
        server = uvicorn.Server(uvicorn.Config(create_signaling_app(admissions=admissions, pairs=pairs, trusted_device_chat=True), log_level="error"))
        server_task = asyncio.create_task(server.serve(sockets=[sock]))
        settings = NetworkSettings(enabled=True, signaling_url=f"ws://127.0.0.1:{port}/connect", portal_board=False)
        try:
            await wait_for(lambda: server.started)
            await c.configure(settings.model_copy(update={"display_name": "C"}))
            await wait_for(lambda: c.chat.scope is not None)
            await c.stop()
            assert DeviceAdmissions(admissions.path).records[c.identity.peer_id].chat_supported
            await asyncio.gather(a.configure(settings.model_copy(update={"display_name": "A"})),
                                 b.configure(settings.model_copy(update={"display_name": "B"})))
            await wait_for(lambda: a.chat.allows_connection(b.identity.peer_id))
            assert not a.store.grants and not b.store.grants
            assert not a.chat.devices[c.identity.peer_id].online
            room = await a.chat.open_room(ChatTargets(peer_ids=[b.identity.peer_id, c.identity.peer_id]))
            document = b"%PDF" + b"A" * (4_100_003 - 4)
            message = ChatSend(id="1" * 32, attachments=[ChatFile(name="报价.pdf", size=len(document))])
            a.chat.store.upload(room.id, message.id, ChatManifest(attachments=message.attachments))
            for offset in range(0, len(document), FILE_CHUNK):
                a.chat.store.upload_chunk(room.id, message.id, 0, offset, document[offset:offset + FILE_CHUNK])
            a.chat.store.send(room.id, message)
            a.chat.changed.set()
            await wait_for(lambda: a.chat.store.pending(room.scope) == [c.identity.peer_id])
            assert b.chat.store.rooms(None)["unread"] == 1
            link = await a.connections.wait_connected(b.identity.peer_id)
            # Cloud-linked devices normally receive a workspace grant. Exercise chat authorization without one.
            with monkeypatch.context() as patch:
                patch.setattr(b, "workspace_grant", lambda _: None)
                with pytest.raises(RuntimeError, match="authorization"):
                    await link.channel.call(PeerCall(operation="graphs"))
            spoofed = ChatPacket(room=room, id="3" * 32, sender=c.identity.peer_id, text="not from C")
            with pytest.raises(RuntimeError, match="not authorized"):
                await link.channel.call(PeerCall(operation="device_chat", chat=spoofed))
            await a.stop()
            await c.configure(settings.model_copy(update={"display_name": "C"}))
            await wait_for(lambda: c.chat.scope is not None and not c.chat.devices[a.identity.peer_id].online)
            assert c.chat.store.rooms(None)["rooms"] == []
            b.chat.store.metadata.set_avatar(b.identity.peer_id, "fox")
            saved_by_b = b.chat.store.history(room.id, None)["messages"][0]
            b.chat.store.mark_read(room.id, saved_by_b["seq"])
            b.chat.store.mark_read(room.id, saved_by_b["seq"])
            b.chat.changed.set()
            assert b.chat.store.unread() == 0
            assert b.chat.store.metadata.receipt_targets(room.scope) == {a.identity.peer_id}
            a = endpoint("A")
            await a.start()
            await wait_for(lambda: not a.chat.store.pending(room.scope))
            await wait_for(lambda: not b.chat.store.metadata.receipt_targets(room.scope))
            states = {entry["target"]: entry["state"]
                      for entry in a.chat.store.history(room.id, None)["messages"][0]["deliveries"]}
            assert states == {b.identity.peer_id: "read", c.identity.peer_id: "delivered"}
            a.chat.request_profiles([b.identity.peer_id])
            await wait_for(lambda: a.chat.store.metadata.avatar(b.identity.peer_id) == "fox")
            for receiver in (b, c):
                saved = receiver.chat.store.history(room.id, None)["messages"][0]
                assert saved["text"] is None and saved["attachments"][0]["size"] == len(document)
                key, file, preview = receiver.chat.store.attachment(room.id, saved["seq"], 0)
                assert file.name == "报价.pdf" and preview is None
                assert b"".join(receiver.chat.store.attachment_chunk(key, 0, offset)
                                for offset in range(0, file.size, FILE_CHUNK)) == document
            reference = ChatMessageRef(sender=a.identity.peer_id, id=message.id)
            b.chat.store.send(room.id, ChatSend(id="2" * 32, text="reply from the inbox", reply_to=reference))
            b.chat.changed.set()
            await wait_for(lambda: not b.chat.store.pending(room.scope))
            for receiver in [a, c]:
                messages = receiver.chat.store.history(room.id, None)["messages"]
                assert [row["text"] for row in messages] == [None, "reply from the inbox"]
                assert messages[1]["reply_to"] == reference.model_dump()
                assert messages[1]["quote"] == {"state": "available", "text": None, "attachments": 1}

            cancelled = ChatSend(id="4" * 32, attachments=[ChatFile(name="large.bin", size=len(document))])
            private = await a.chat.open_room(ChatTargets(peer_ids=[b.identity.peer_id]))
            interrupted = asyncio.Event()
            release = asyncio.Event()
            original = b.chat.accept

            async def hold_first_chunk(peer, packet, transfer=None, recall=None):
                ack = await original(peer, packet, transfer, recall)
                if isinstance(transfer, ChatChunk) and transfer.id == cancelled.id:
                    interrupted.set()
                    await release.wait()
                return ack

            b.chat.accept = hold_first_chunk
            a.chat.store.upload(private.id, cancelled.id, ChatManifest(attachments=cancelled.attachments))
            for offset in range(0, len(document), FILE_CHUNK):
                a.chat.store.upload_chunk(private.id, cancelled.id, 0, offset, document[offset:offset + FILE_CHUNK])
            a.chat.store.send(private.id, cancelled)
            a.chat.changed.set()
            try:
                await asyncio.wait_for(interrupted.wait(), 10)
                a.chat.store.cancel(private.id, cancelled.id)
                assert a.chat.store.history(private.id, None)["messages"][0]["deliveries"][0]["state"] == "cancelling"
            finally:
                release.set()
            await wait_for(lambda: not a.chat.store.pending(private.scope))
            assert a.chat.store.history(private.id, None)["messages"][0]["deliveries"][0]["state"] == "cancelled"
            key = (private.id, a.identity.peer_id, cancelled.id)
            with b.chat.store.connect() as db:
                assert b.chat.store.files.lookup(db, key) == (None, "cancelled")
                assert b.chat.store.files.offsets(db, key) == []
            assert private.id not in {item["room"]["id"] for item in b.chat.store.rooms(None)["rooms"]}

            for index, text in enumerate(("first private message", "same private chat"), start=5):
                a.chat.store.send(private.id, ChatSend(id=str(index) * 32, text=text))
                a.chat.changed.set()
                await wait_for(lambda: not a.chat.store.pending(private.scope))
                inbox = b.chat.store.rooms(None)["rooms"]
                assert {item["room"]["id"] for item in inbox} == {room.id, private.id}
                assert inbox[0]["room"]["id"] == private.id
                assert inbox[0]["unread"] == index - 4
                assert inbox[0]["latest"]["text"] == text
            assert (await b.chat.open_room(ChatTargets(peer_ids=[a.identity.peer_id]))).id == private.id
            # Recall a delivered attachment while one original recipient is offline.
            await c.stop()
            a.chat.store.recalls.request(room.id, message.id)
            a.chat.changed.set()
            await wait_for(lambda: b.chat.store.history(room.id, None)["messages"][0]["recalled"])
            await wait_for(lambda: a.chat.store.recalls.targets(room.scope) == [c.identity.peer_id])
            await a.stop()
            a = endpoint("A")
            await a.start()
            await c.configure(settings.model_copy(update={"display_name": "C"}))
            await wait_for(lambda: not a.chat.store.recalls.targets(room.scope))
            assert c.chat.store.history(room.id, None)["messages"][0]["recalled"]
            for receiver in (b, c):
                saved, reply = receiver.chat.store.history(room.id, None)["messages"]
                assert reply["quote"] == {"state": "recalled"}
                with pytest.raises(KeyError):
                    receiver.chat.store.attachment(room.id, saved["seq"], 0)
        finally:
            await asyncio.gather(a.stop(), b.stop(), c.stop())
            server.should_exit = True
            await asyncio.wait_for(server_task, 10)
            sock.close()

    asyncio.run(scenario())
