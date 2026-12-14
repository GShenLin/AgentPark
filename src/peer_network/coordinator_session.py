"""One coordinator generation: a responsive reader and ordered peer workers.

Only transport/control work runs in the reader. Each peer has a bounded FIFO,
so SDP and ICE remain ordered while slow peers cannot block other sessions.
Workers belong to this generation and are cancelled before reconnecting.
"""
from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING
from websockets.asyncio.client import ClientConnection
from src.runtime_supervision import runtime_supervisor

from .diagnostics import record_failure
from .device_chat_contracts import CHAT_PROTOCOL
from .device_installation import DEVICE_ACCOUNTS_CHAT_PROTOCOL
from .ice import CREDENTIAL_SECONDS, REFRESH_SECONDS, IceLease
from .identity import peer_id
from .identity import SIGNAL_TTL_SECONDS

if TYPE_CHECKING:
    from .service import PeerNetworkService

MAX_PEERS = 100
MAX_PENDING_SIGNALS = 132  # offer + up to 129 trickle updates + close
OPERATION_TIMEOUT = 40.0


@dataclass
class PeerInbox:
    queue: asyncio.Queue[tuple[str, dict]] = field(default_factory=lambda: asyncio.Queue(MAX_PENDING_SIGNALS))
    closing: bool = False
    connecting: bool = False


class CoordinatorSession:
    def __init__(self, service: PeerNetworkService, socket: ClientConnection, generation: str):
        self.service = service
        self.socket = socket
        self.generation = generation
        self.inboxes: dict[str, PeerInbox] = {}
        self.group: asyncio.TaskGroup | None = None
        self.retired_portals: dict[str, float] = {}

    def retire_portal(self, peer: str) -> None:
        now = time.monotonic()
        self.retired_portals = {key: expiry for key, expiry in self.retired_portals.items() if expiry > now}
        if peer not in self.retired_portals and len(self.retired_portals) >= 1000:
            raise ConnectionError("Coordinator terminal session limit exceeded.")
        self.retired_portals[peer] = now + SIGNAL_TTL_SECONDS

    def submit(self, peer: str, kind: str, packet: dict) -> None:
        # Candidates already in flight after a terminal result cannot resurrect
        # that browser identity or generate a cascade of failure packets.
        if kind == "portal_signal" and self.retired_portals.get(peer, 0) > time.monotonic():
            return
        inbox = self.inboxes.get(peer)
        if inbox is None:
            if len(self.inboxes) >= MAX_PEERS:
                raise ConnectionError("Coordinator peer work limit exceeded.")
            inbox = self.inboxes[peer] = PeerInbox()
            assert self.group is not None
            self.group.create_task(self.work(peer, inbox), name=f"peer-signal-{peer[:12]}")
        if kind == "connect":
            if inbox.connecting:
                return
            inbox.connecting = True
        if kind == "portal_close":
            self.retire_portal(peer)
            inbox.closing = True
            self.service.clear_portal_ticket(peer)
        try:
            inbox.queue.put_nowait((kind, packet))
        except asyncio.QueueFull as exc:
            # Never silently drop an ICE update or block the coordinator reader.
            raise ConnectionError("Coordinator peer signal queue overflow.") from exc

    async def work(self, peer: str, inbox: PeerInbox) -> None:
        try:
            while not inbox.queue.empty():
                kind, packet = inbox.queue.get_nowait()
                try:
                    async with asyncio.timeout(OPERATION_TIMEOUT):
                        async with self.service.connections.serialized(peer):
                            if kind == "portal_close":
                                link = self.service.connections.links.get(peer)
                                if link is not None and link.portal:
                                    await self.service.connections.remove(peer)
                            elif kind == "portal_signal":
                                if not inbox.closing:
                                    await self.service.accept_portal(packet)
                            elif kind == "signal":
                                await self.service.connections.accept(packet["signal"])
                            elif kind == "connect":
                                await self.service.connections.connect(peer)
                    self.service.errors.pop(peer, None)
                except Exception as exc:
                    self.service.errors[peer] = f"{type(exc).__name__}: peer {kind} failed"
                    record_failure("peer_session_operation_failed", exc, peer_id=peer,
                                   operation=kind, generation=self.generation,
                                   timeout_seconds=OPERATION_TIMEOUT)
                    if kind == "portal_signal" and not inbox.closing:
                        inbox.closing = True
                        self.retire_portal(peer)
                        await self.service.report_portal_failure(peer, packet["signal"]["session_id"],
                            timed_out=isinstance(exc, TimeoutError), coordinator=self.socket)
                        self.service.clear_portal_ticket(peer)
                        await self.service.connections.remove(peer)
                finally:
                    if kind == "connect":
                        inbox.connecting = False
        finally:
            del self.inboxes[peer]

    async def receive(self) -> None:
        async for raw in self.socket:
            packet = json.loads(raw)
            kind = packet.get("kind")
            if kind in {"pairing_directory", "pairing_result"}:
                await self.service.cloud_pairs.receive(packet)
            elif kind == "remote_directory":
                self.service.remote.receive(packet)
            elif kind == "chat_directory" and self.service.chat and self.socket.subprotocol in {CHAT_PROTOCOL, DEVICE_ACCOUNTS_CHAT_PROTOCOL}:
                self.service.chat.receive_directory(packet)
            elif kind == "ice":
                if set(packet) != {"kind", "ice"}:
                    raise ValueError("Invalid ICE credential response.")
                lease = IceLease.model_validate(packet["ice"])
                lease.require_fresh()
                self.service.ice_lease = lease
                self.service.connections.pool.changed.set()
            elif kind == "unavailable":
                self.service.errors[packet["peer_id"]] = "Peer is offline at the coordinator."
            elif kind == "portal_close":
                self.submit(packet["peer_id"], kind, packet)
            elif kind in {"signal", "portal_signal"}:
                self.submit(peer_id(packet["signal"]["public_key"]), kind, packet)
            else:
                raise ValueError("Unknown coordinator packet.")
        raise ConnectionError("Coordinator closed the connection.")

    async def maintain(self) -> None:
        while True:
            async with asyncio.timeout(10):
                await self.service.remote.publish()
                lease = self.service.ice_lease
                if lease and lease.expires_at - time.time() < CREDENTIAL_SECONDS - REFRESH_SECONDS:
                    async with self.service.send_lock:
                        await self.socket.send(json.dumps({"kind": "ice_refresh"}))
            for peer in list(self.service.cloud_pairs.devices):
                if (self.service.cloud_pairs.linked(peer) and not self.service.connections.prefers_lan(peer)
                        and self.service.connections.status(peer) != "connected"):
                    self.submit(peer, "connect", {})
            for peer, link in list(self.service.connections.links.items()):
                ticket = self.service.portal_tickets.get(peer)
                if link.portal and (link.pc.connectionState in {"failed", "closed"}
                                    or ticket is None or self.service.portal_ticket_expired(peer)):
                    if link.pc.connectionState == "failed" and ticket is not None:
                        await self.service.report_portal_failure(peer, link.session_id, timed_out=False,
                                                                 coordinator=self.socket)
                    runtime_supervisor.record("peer_portal_retired", peer_id=peer,
                                              session_id=link.session_id, generation=self.generation,
                                              connection_state=link.pc.connectionState)
                    self.submit(peer, "portal_close", {})
            await asyncio.sleep(5)

    async def run(self) -> None:
        async with asyncio.TaskGroup() as group:
            self.group = group
            if self.service.store.settings.portal_board:
                group.create_task(self.service.connections.pool.run(), name="peer-candidate-pool")
            group.create_task(self.maintain(), name="peer-coordinator-maintenance")
            if self.service.chat and self.socket.subprotocol in {CHAT_PROTOCOL, DEVICE_ACCOUNTS_CHAT_PROTOCOL}:
                group.create_task(self.service.chat.run(), name="device-chat-delivery")
            try:
                await self.receive()
            finally:
                # Mark offline before cancellation/cleanup of the peer workers.
                self.service.socket = None
                self.service.enrollment_state = "disconnected"
                self.service.remote.reset()
                if self.service.chat:
                    self.service.chat.reset()
