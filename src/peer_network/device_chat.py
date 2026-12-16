from __future__ import annotations

import asyncio
import base64
import logging
import sqlite3
import time
from collections import deque
from pathlib import Path

from pydantic import TypeAdapter

from .channel import PeerChannel
from .contracts import PeerCall
from .device_chat_contracts import (
    FILE_CHUNK, QUOTED_REPLIES, ChatAck, ChatCancel, ChatChunk, ChatDevice, ChatDirectory, ChatGroupSettings,
    ChatOffer, ChatPacket, ChatProfile, ChatReadReceipt, ChatRecall, ChatReplyCapability, ChatTargets, ChatTransfer, ChatTransferAck,
)
from .device_chat_rooms import verify_room
from .device_chat_store import ChatStore
from .identity import peer_id

LOGGER = logging.getLogger(__name__)
REPLY_PROBE = TypeAdapter(ChatReplyCapability | ChatProfile)


class DeviceChat:
    """Device-scoped IM; coordinator admission never grants Board or Agent access."""

    def __init__(self, service, path: Path):
        self.service = service
        self.store = ChatStore(path, service.identity)
        self.devices: dict[str, ChatDevice] = {}
        self.scope: str | None = None
        self.changed = asyncio.Event()
        self.profile_requests: set[str] = set()
        self.profile_checked: dict[str, float] = {}
        self.legacy_peers: dict[str, tuple[PeerChannel, float]] = {}

    def receive_directory(self, packet: dict) -> None:
        directory = ChatDirectory.model_validate(packet)
        devices = {device.peer_id: device for device in directory.devices}
        me = devices.pop(self.store.me, None)
        if not me or not me.online:
            raise ValueError("The chat directory does not contain the current device.")
        self.scope = peer_id(self.service.coordinator_public_key)
        self.devices = devices
        online = {peer for peer, device in devices.items() if device.online}
        self.profile_requests.intersection_update(online)
        self.profile_checked = {peer: checked for peer, checked in self.profile_checked.items() if peer in online}
        self.legacy_peers = {peer: probe for peer, probe in self.legacy_peers.items() if peer in online}
        self.changed.set()

    def reset(self) -> None:
        self.scope = None
        self.devices = {}
        self.profile_requests.clear()
        self.profile_checked.clear()
        self.legacy_peers.clear()
        self.changed.set()

    def allows_connection(self, peer: str) -> bool:
        device = self.devices.get(peer)
        return self.scope is not None and self.service.coordinator_connected and device is not None and device.online

    def request_profiles(self, members: list[str]) -> None:
        now = time.monotonic()
        due = {peer for peer in members if self.allows_connection(peer)
               and peer not in self.profile_requests and not self.legacy(peer)
               and self.profile_checked.get(peer, 0) <= now}
        if due:
            self.profile_requests.update(due)
            self.changed.set()

    def legacy(self, peer: str) -> bool:
        probe = self.legacy_peers.get(peer)
        return bool(probe and not probe[0].closed and probe[1] > time.monotonic())

    async def sync(self, peer: str, receipt: ChatReadReceipt | None, *, capability: str = "") -> dict:
        if not self.allows_connection(peer) or (receipt is not None and receipt.scope != self.scope):
            raise PermissionError("Device chat sender is not authorized by this device center.")
        if receipt is not None:
            await asyncio.to_thread(self.store.metadata.accept_receipt, peer, self.store.me, receipt)
        elif capability == QUOTED_REPLIES:
            return ChatReplyCapability(kind=QUOTED_REPLIES).model_dump()
        avatar = await asyncio.to_thread(self.store.metadata.avatar, self.store.me)
        return ChatProfile(avatar=avatar).model_dump()

    async def open_room(self, targets: ChatTargets):
        room = await asyncio.to_thread(self.store.open_room, self.scope, targets.peer_ids, set(self.devices))
        self.changed.set()
        return room

    async def update_group(self, room_id: str, settings: ChatGroupSettings):
        room = await asyncio.to_thread(self.store.update_group, room_id, settings, self.scope, set(self.devices))
        self.changed.set()
        return room

    async def accept(self, peer: str, packet: ChatPacket | None, transfer: ChatTransfer | None = None,
                     recall: ChatRecall | None = None) -> dict:
        if sum(item is not None for item in (packet, transfer, recall)) != 1:
            raise ValueError("Expected exactly one device chat operation.")
        item = packet or transfer or recall
        if not self.allows_connection(peer) or peer != item.sender or item.room.scope != self.scope:
            raise PermissionError("Device chat sender is not authorized by this device center.")
        owner = verify_room(item.room)
        if peer not in item.room.members or (packet is not None and not packet.is_message and peer != owner):
            raise PermissionError("The sender is not permitted to send this chat packet.")
        if recall is not None:
            if self.store.me not in recall.room.members:
                raise PermissionError("This device is not a recipient of the recall.")
            return (await asyncio.to_thread(self.store.recalls.receive, recall)).model_dump()
        if transfer is not None:
            if self.store.me not in transfer.room.members:
                raise PermissionError("This device is not a recipient of the transfer.")
            data = base64.b64decode(transfer.data, validate=True) if isinstance(transfer, ChatChunk) else None
            return (await asyncio.to_thread(self.store.receive_transfer, transfer, owner, data)).model_dump()
        ack = await asyncio.to_thread(self.store.receive, packet, owner)
        return ack.model_dump()

    async def deliver_files(self, channel, seq: int, target: str, packet: ChatPacket) -> bool:
        envelope = {"room": packet.room, "id": packet.id, "sender": packet.sender}

        async def call(transfer: ChatTransfer) -> ChatTransferAck:
            if not self.allows_connection(target) or self.scope != packet.room.scope:
                raise ConnectionError("The authorized chat connection ended.")
            reply = ChatTransferAck.model_validate(await channel.call(PeerCall(operation="device_chat", chat_transfer=transfer)))
            if reply.id != packet.id:
                raise ValueError("Attachment acknowledgement does not match the queued message.")
            return reply

        async def stop() -> bool:
            reply = await call(ChatCancel(**envelope))
            await asyncio.to_thread(self.store.complete, seq, target, reply.error or (None if reply.committed else "cancelled"))
            return False

        state = await asyncio.to_thread(self.store.begin_transfer, seq, target)
        if state != "pending":
            return await stop() if state == "cancelling" else False
        reply = await call(ChatOffer(**envelope, attachments=packet.attachments))
        while True:
            if reply.error:
                await asyncio.to_thread(self.store.complete, seq, target, reply.error)
                return False
            offsets = reply.offsets
            if len(offsets) != len(packet.attachments) or any(offset > file.size or (offset != file.size and offset % FILE_CHUNK)
                    for offset, file in zip(offsets, packet.attachments)):
                raise ValueError("Invalid attachment offsets from recipient.")
            if not await asyncio.to_thread(self.store.progress, seq, target, sum(offsets)):
                return await stop()
            position = next((i for i, file in enumerate(packet.attachments) if offsets[i] < file.size), None)
            if position is None:
                return True
            offset = offsets[position]
            data = await asyncio.to_thread(self.store.outgoing_chunk, packet, position, offset)
            reply = await call(ChatChunk(**envelope, position=position, offset=offset, data=base64.b64encode(data).decode("ascii")))
            if not reply.error and reply.offsets != [value + (len(data) if i == position else 0) for i, value in enumerate(offsets)]:
                raise ValueError("Recipient did not acknowledge the complete chunk.")

    async def delivery_channel(self, scope: str, target: str):
        await self.service.connect(target)
        link = await self.service.connections.wait_connected(target)
        if not self.allows_connection(target) or self.scope != scope or link.portal:
            raise ConnectionError("The authorized chat connection ended.")
        return link.channel

    async def fetch_profile(self, channel: PeerChannel, target: str) -> None:
        # The empty v3 request returns an operation error on older peers. Only
        # send the extended receipt field after the peer answers this probe.
        try:
            result = await channel.call(PeerCall(operation="device_chat"))
        except RuntimeError as exc:
            if str(exc) != "Expected exactly one device chat operation.":
                raise
            self.legacy_peers[target] = (channel, time.monotonic() + 60)
            self.profile_checked.pop(target, None)
        else:
            profile = ChatProfile.model_validate(result)
            await asyncio.to_thread(self.store.metadata.set_avatar, target, profile.avatar)
            self.legacy_peers.pop(target, None)
            self.profile_checked[target] = time.monotonic() + 10
        self.profile_requests.discard(target)

    async def deliver(self, scope: str, target: str) -> None:
        channel = None
        profile_checked = False
        replies_supported = None
        for _ in range(16):
            if not self.allows_connection(target) or self.scope != scope:
                return
            recall = await asyncio.to_thread(self.store.recalls.next, scope, target)
            if recall is not None:
                channel = channel or await self.delivery_channel(scope, target)
                ack = ChatAck.model_validate(await channel.call(PeerCall(operation="device_chat", chat_recall=recall)))
                if ack.id != recall.id or ack.error:
                    raise ValueError(f"Recall was not acknowledged: {ack.error or 'message ID mismatch'}")
                await asyncio.to_thread(self.store.recalls.complete, recall, target)
                continue
            receipt = None
            if not self.legacy(target):
                receipt = await asyncio.to_thread(self.store.metadata.next_receipt, scope, target)
            if target in self.profile_requests or (receipt is not None and not profile_checked):
                channel = channel or await self.delivery_channel(scope, target)
                await self.fetch_profile(channel, target)
                profile_checked = True
            if receipt is not None and not self.legacy(target):
                channel = channel or await self.delivery_channel(scope, target)
                seqs, read_receipt = receipt
                result = await channel.call(PeerCall(operation="device_chat", chat_read_receipt=read_receipt))
                profile = ChatProfile.model_validate(result)
                await asyncio.to_thread(self.store.metadata.set_avatar, target, profile.avatar)
                await asyncio.to_thread(self.store.metadata.complete_receipt, seqs)
            pending = await asyncio.to_thread(self.store.next_packet, scope, target)
            if pending is None:
                if receipt is not None and not self.legacy(target):
                    continue
                return
            seq, packet = pending
            channel = channel or await self.delivery_channel(scope, target)
            if packet.reply_to:
                if replies_supported is None:
                    replies_supported = await self.supports_replies(channel)
                if not replies_supported:
                    await asyncio.to_thread(self.store.complete, seq, target, "reply_unsupported")
                    continue
            if packet.attachments and not await self.deliver_files(channel, seq, target, packet):
                continue
            if not await asyncio.to_thread(self.store.progress, seq, target):
                continue
            result = await channel.call(PeerCall(operation="device_chat", chat=packet))
            ack = ChatAck.model_validate(result)
            if ack.id != packet.id:
                raise ValueError("Chat acknowledgement does not match the queued message.")
            await asyncio.to_thread(self.store.complete, seq, target, ack.error)

    async def supports_replies(self, channel: PeerChannel) -> bool:
        # Older endpoints treat this as an ordinary profile request or reject the empty packet.
        try:
            result = await channel.call(PeerCall(operation="device_chat", text=QUOTED_REPLIES))
        except RuntimeError as exc:
            if str(exc) != "Expected exactly one device chat operation.":
                raise
            return False
        return isinstance(REPLY_PROBE.validate_python(result), ChatReplyCapability)

    async def run(self) -> None:
        # Short batches per recipient preserve FIFO and keep a slow recipient
        # from blocking delivery to other online group members.
        active: dict[str, asyncio.Task] = {}
        retry: dict[str, tuple[float, int]] = {}
        waiting = deque[str]()

        async def send_to(scope: str, target: str) -> None:
            try:
                await self.deliver(scope, target)
            except (OSError, RuntimeError, ValueError, sqlite3.OperationalError) as exc:
                attempts = retry.get(target, (0, 0))[1] + 1
                retry[target] = (time.monotonic() + min(2 ** min(attempts, 6), 60), attempts)
                LOGGER.warning("Device chat delivery to %s delayed (%s): %s", target[:12], type(exc).__name__, exc)
            else:
                retry.pop(target, None)
            finally:
                active.pop(target, None)
                self.changed.set()

        async with asyncio.TaskGroup() as group:
            while True:
                self.changed.clear()
                scope = self.scope
                if scope is not None and len(active) < 4:
                    pending = set(await asyncio.to_thread(self.store.pending, scope))
                    pending.update(await asyncio.to_thread(self.store.recalls.targets, scope))
                    receipts = await asyncio.to_thread(self.store.metadata.receipt_targets, scope)
                    pending.update(target for target in receipts if not self.legacy(target))
                    pending.update(self.profile_requests)
                    retry = {target: info for target, info in retry.items() if self.allows_connection(target)}
                    waiting = deque(target for target in waiting if target in pending)
                    waiting.extend(sorted(pending.difference(waiting)))
                    for _ in range(len(waiting)):
                        target = waiting.popleft()
                        waiting.append(target)
                        if target not in active and self.allows_connection(target) and time.monotonic() >= retry.get(target, (0, 0))[0]:
                            active[target] = group.create_task(send_to(scope, target), name=f"chat-send-{target[:12]}")
                        if len(active) >= 4:
                            break
                try:
                    async with asyncio.timeout(2):
                        await self.changed.wait()
                except TimeoutError:
                    continue
