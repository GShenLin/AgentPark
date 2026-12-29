from __future__ import annotations

import asyncio
import time
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass, field

from src.runtime_supervision import runtime_supervisor

from .channel import PeerChannel
from .contracts import (
    BILLING_CHANNEL, BILLING_OPERATIONS, BILLING_TASK_CHANNEL, REMOTE_DIRECTORY_CHANNEL, PeerCall, Signal,
)
from .identity import SIGNAL_TTL_SECONDS, verify_signal
from .portal_ice import PORTAL_SIGNAL, PortalIceCandidate, PortalIceOrder, apply_candidate
from .connection_cleanup import ConnectionCleanup
from .candidate_pool import CandidatePool
from .egress_contract import EGRESS_CHANNEL, EGRESS_LOAD_CHANNEL, MODEL_CHANNEL
from .rtc_backend import get_rtc_backend


@dataclass
class Link:
    session_id: str
    pc: object
    created_at: float
    channel: PeerChannel | None = None
    portal: bool = False
    portal_ice: PortalIceOrder | None = None
    lan: bool = False
    billing_inbound: dict[str, PeerChannel] = field(default_factory=dict)
    billing_outbound: dict[str, PeerChannel] = field(default_factory=dict)
    remote_directory_inbound: PeerChannel | None = None
    remote_directory_outbound: PeerChannel | None = None


class PeerConnections:
    def __init__(self, service):
        self.service = service
        self.links: dict[str, Link] = {}
        self.seen: dict[tuple[str, str, str], float] = {}
        self.changed = asyncio.Event()
        self._locks: dict[str, tuple[asyncio.Lock, int]] = {}
        self.cleanup = ConnectionCleanup()
        self.pool = CandidatePool(self.configuration, self._dispose_prepared)

    async def _dispose_prepared(self, pc) -> None:
        await self.cleanup.close("candidate-pool", Link("candidate-pool", pc, time.monotonic()))

    def configuration(self):
        self.cleanup.require_capacity()
        servers = [{"urls": url} for url in self.service.store.settings.stun_urls]
        if self.service.ice_lease is not None:
            self.service.ice_lease.require_fresh()
            servers.extend(server.model_dump() for server in self.service.ice_lease.ice_servers)
        return get_rtc_backend().make_configuration(servers)

    @asynccontextmanager
    async def serialized(self, peer: str):
        lock, users = self._locks.get(peer, (asyncio.Lock(), 0))
        self._locks[peer] = (lock, users + 1)
        try:
            async with lock:
                yield
        finally:
            _, users = self._locks[peer]
            if users == 1:
                del self._locks[peer]
            else:
                self._locks[peer] = (lock, users - 1)

    async def _dispose(self, peer: str, link: Link) -> None:
        egress = getattr(self.service, "egress", None)
        if egress is not None:
            egress.close_peer(peer)
        if link.channel:
            link.channel.close()
        for billing in (*link.billing_inbound.values(), *link.billing_outbound.values()):
            billing.close()
        for directory_channel in (link.remote_directory_inbound, link.remote_directory_outbound):
            if directory_channel:
                directory_channel.close()
        remote = getattr(self.service, "remote", None)
        if remote is not None:
            remote.on_link_closed(peer, link)
        self.changed.set()

        await self.cleanup.close(peer, link)

    async def remove(self, peer: str, *, expected: Link | None = None) -> None:
        if expected is not None and self.links.get(peer) is not expected:
            return
        link = self.links.pop(peer, None)
        if link:
            await self._dispose(peer, link)
        self.changed.set()

    async def close(self, *, cloud_only: bool = False) -> None:
        await asyncio.gather(*(self.remove(peer, expected=link) for peer, link in list(self.links.items())
                               if not (cloud_only and link.lan)))
        await self.cleanup.drain()

    async def new(self, peer: str, session_id: str, *, lan: bool = False) -> Link:
        backend = get_rtc_backend()
        await self.remove(peer)
        self.cleanup.require_capacity()
        configuration = backend.make_configuration([]) if lan else self.configuration()
        pc = None if lan else self.pool.claim(configuration)
        if pc is None:
            pc = backend.create_peer_connection(configuration)
        link = Link(session_id, pc, time.monotonic(), lan=lan)
        self.links[peer] = link
        self.changed.set()

        @pc.on("datachannel")
        def on_channel(channel):
            if not link.portal and self.links.get(peer) is link:
                if channel.label == MODEL_CHANNEL:
                    gateway = getattr(self.service, "model_gateway", None)
                    if gateway is None or not channel.ordered or not self.service.paired(peer, lan=link.lan):
                        channel.close()
                    else:
                        gateway.accept(peer, link, channel)
                    return
                if channel.label == EGRESS_CHANNEL:
                    self.service.egress.accept(peer, channel)
                    return
                if channel.label == EGRESS_LOAD_CHANNEL:
                    self.service.egress.accept_load(peer, channel)
                    return
                if channel.label in BILLING_OPERATIONS:
                    self.bind_billing(peer, link, channel)
                    return
                if channel.label == REMOTE_DIRECTORY_CHANNEL:
                    self.service.remote.bind_lan_directory(peer, link, channel)
                    return
            if channel.label != "agentpark.v1" or link.channel is not None or not channel.ordered:
                channel.close()
                return
            self.bind(peer, link, channel)

        @pc.on("connectionstatechange")
        def state_changed():
            self.changed.set()
            if pc.connectionState == "failed":
                if self.links.get(peer) is link:
                    self.service.errors[peer] = (
                        "局域网直连失败，请检查两台设备之间的网络和防火墙。"
                        if link.lan else "设备连接失败，请检查网络及云端 STUN/TURN 服务是否可达。"
                    )
                runtime_supervisor.record("peer_transport_failed", level="error", peer_id=peer,
                                          session_id=link.session_id, ice_state=pc.iceConnectionState)
                if link.channel:
                    link.channel.close()
            elif pc.connectionState == "connected":
                runtime_supervisor.record("peer_transport_connected", peer_id=peer,
                                          session_id=link.session_id, ice_state=pc.iceConnectionState,
                                          elapsed_ms=round((time.monotonic() - link.created_at) * 1000))

        return link

    def bind(self, peer: str, link: Link, channel) -> None:
        async def dispatch(call):
            if link.portal:
                return await self.service.dispatch_portal(peer, call)
            if not self.service.paired(peer, lan=link.lan) and not self.service.cloud_pairs.allows_established(peer, link):
                raise PermissionError("设备尚未互联。")
            if call.operation in BILLING_OPERATIONS.values():
                raise PermissionError("Peer billing requires the dedicated billing channel.")
            if call.operation == "remote_directory":
                raise PermissionError("Remote directory requires the dedicated remote directory channel.")
            grant = self.service.workspace_grant(peer)
            if grant is not None and grant.read_only and call.operation in {"remote_workspace", "device_chat", "node_sync"}:
                raise PermissionError("This device is read-only.")
            if call.operation == "remote_workspace":
                return await self.service.remote.accept(peer, call, link=link)
            if call.operation == "device_chat":
                if not self.service.chat:
                    raise PermissionError("Device chat is not enabled on this endpoint.")
                if call.chat is None and call.chat_transfer is None and call.chat_recall is None:
                    return await self.service.chat.sync(peer, call.chat_read_receipt, capability=call.text)
                if call.chat_read_receipt is not None:
                    raise ValueError("Expected exactly one device chat operation.")
                return await self.service.chat.accept(peer, call.chat, call.chat_transfer, call.chat_recall)
            # Resolve grants for every operation, including already established sessions.
            if grant is None:
                raise PermissionError("Peer authorization has been revoked.")
            if call.operation == "board_http":
                if call.http is None or self.service.board_dispatch is None:
                    raise PermissionError("Remote Board is unavailable.")
                return await self.service.board_dispatch(peer, call.http, peer_grant=grant)
            return await self.service.dispatch(grant, call)
        link.channel = PeerChannel(channel, dispatch)

        def on_open() -> None:
            self.changed.set()
            if link.lan and not link.portal and self.links.get(peer) is link:
                self.service.remote.schedule_lan_refresh(peer, link)

        channel.on("open", on_open)
        channel.on("close", self.changed.set)
        if channel.readyState == "open":
            on_open()
        self.changed.set()

    def allows_billing_transport(self, peer: str, link: Link) -> bool:
        if link.portal or self.links.get(peer) is not link or not self.service.paired(peer, lan=link.lan):
            return False
        if link.lan:
            return peer in self.service.store.grants
        return bool(self.service.chat and self.service.chat.allows_connection(peer))

    def bind_billing(self, peer: str, link: Link, channel) -> None:
        label = channel.label
        inbound = link.billing_inbound.get(label)
        if not self.allows_billing_transport(peer, link) or not channel.ordered or (
            inbound is not None and not inbound.closed
        ):
            channel.close()
            return

        async def dispatch(call: PeerCall) -> dict:
            if not self.allows_billing_transport(peer, link) or call.operation != BILLING_OPERATIONS[label]:
                raise PermissionError("This device billing request is not authorized.")
            grant = self.service.store.grants.get(peer)
            if grant is None or not grant.share_billing:
                return {"status": "permission_required"}
            return {"status": "ok", "snapshot": await self.service.dispatch(grant, call)}

        link.billing_inbound[label] = PeerChannel(channel, dispatch)

    async def billing_month(self, peer: str, month: str) -> dict:
        return await self._billing_request(peer, BILLING_CHANNEL, PeerCall(operation="billing_month", billing_month=month))

    async def billing_day(self, peer: str, day: str) -> dict:
        return await self._billing_request(peer, BILLING_TASK_CHANNEL, PeerCall(operation="billing_day", billing_day=day))

    async def _billing_request(self, peer: str, label: str, call: PeerCall) -> dict:
        invalid_state = get_rtc_backend().invalid_state_errors()

        link = self.links.get(peer)
        if link is None or not self.allows_billing_transport(peer, link) or self.status(peer) != "connected":
            raise ConnectionError("Device has no active billing connection.")

        async def reject_call(call: PeerCall) -> dict:
            raise PermissionError("Outgoing billing channels cannot serve requests.")

        try:
            rpc = link.billing_outbound.get(label)
            if rpc is None or rpc.closed:
                channel = link.pc.createDataChannel(label, ordered=True)
                rpc = link.billing_outbound[label] = PeerChannel(channel, reject_call)
            return await rpc.call(call)
        except invalid_state as exc:
            raise ConnectionError("The device billing channel was closed.") from exc

    async def wait_connected(self, peer: str, timeout: float = 35) -> Link:
        async with asyncio.timeout(timeout):
            while True:
                self.changed.clear()
                link = self.links.get(peer)
                if link and link.channel and link.channel.ready.is_set() and not link.channel.closed:
                    return link
                if link and link.pc.connectionState in {"failed", "closed"}:
                    raise ConnectionError("Remote peer connection failed.")
                await self.changed.wait()

    @asynccontextmanager
    async def _negotiation(self, peer: str, link: Link):
        """Release failed negotiation resources without closing a newer session."""
        try:
            yield
        except BaseException:
            if self.links.get(peer) is link:
                del self.links[peer]
            await self._dispose(peer, link)
            raise

    def prefers_lan(self, peer: str) -> bool:
        link = self.links.get(peer)
        return (peer in self.service.store.lan_devices and self.service.paired(peer, lan=True)) or bool(
            link is not None and link.lan and link.pc.connectionState not in {"failed", "closed"}
        )

    def allows_connection(self, peer: str) -> bool:
        return self.service.paired(peer)

    async def connect(self, peer: str) -> None:
        if self.prefers_lan(peer):
            return
        coordinator = self.service.socket
        if not self.allows_connection(peer):
            raise PermissionError("The device is not authorized for a peer connection.")
        existing = self.links.get(peer)
        if existing and existing.pc.connectionState not in {"closed", "failed"} and not (existing.channel and existing.channel.closed):
            if time.monotonic() - existing.created_at < 40 or existing.pc.connectionState == "connected":
                return
        if self.service.identity.peer_id > peer:
            # The responder waits for a fresh offer. Keeping a failed link here
            # would make wait_connected reject before that offer can arrive.
            if existing:
                await self.remove(peer)
            await self.service.send_signal("connect", peer, uuid.uuid4().hex, coordinator=coordinator)
            return
        link = await self.new(peer, uuid.uuid4().hex)
        async with self._negotiation(peer, link):
            self.bind(peer, link, link.pc.createDataChannel("agentpark.v1", ordered=True))
            async with asyncio.timeout(30):
                await link.pc.setLocalDescription(await link.pc.createOffer())
            await self.service.send_signal("offer", peer, link.session_id, link.pc.localDescription.sdp,
                                           coordinator=coordinator)

    async def accept(self, raw: dict, *, portal: bool = False) -> None:
        backend = get_rtc_backend()
        signal = PORTAL_SIGNAL.validate_python(raw) if portal else Signal.model_validate(raw)
        peer = verify_signal(signal, self.service.identity.peer_id)
        if isinstance(signal, PortalIceCandidate):
            link = self.links.get(peer)
            if link is None or not link.portal or link.portal_ice is None:
                raise ValueError("ICE candidate has no admitted Board connection.")
            link.portal_ice.accept(signal)
            await apply_candidate(link.pc, signal)
            return
        if not portal and not self.allows_connection(peer):
            raise PermissionError("Signal from unauthorized device rejected.")
        if not portal and self.prefers_lan(peer):
            return
        now = time.monotonic()
        self.seen = {key: expiry for key, expiry in self.seen.items() if expiry > now}
        key = (peer, signal.kind, signal.session_id)
        if key in self.seen:
            raise ValueError("Replayed peer signal.")
        self.seen[key] = now + SIGNAL_TTL_SECONDS
        if signal.kind == "connect":
            if peer < self.service.identity.peer_id:
                raise ValueError("Only the designated responder can request an offer.")
            await self.connect(peer)
        elif signal.kind == "offer":
            coordinator = self.service.socket
            if not portal and peer > self.service.identity.peer_id:
                raise ValueError("Offer from a non-designated initiator.")
            old = self.links.get(peer)
            if old and old.pc.connectionState == "connected" and not (old.channel and old.channel.closed):
                raise ValueError("Existing connection is still active.")
            link = await self.new(peer, signal.session_id)
            async with self._negotiation(peer, link):
                link.portal = portal
                if portal:
                    link.portal_ice = PortalIceOrder()
                    link.portal_ice.accept(signal)
                async with asyncio.timeout(30):
                    await link.pc.setRemoteDescription(backend.make_session_description(signal.sdp, "offer"))
                    await link.pc.setLocalDescription(await link.pc.createAnswer())
                await self.service.send_signal("answer", peer, signal.session_id, link.pc.localDescription.sdp,
                                               coordinator=coordinator)
                runtime_supervisor.record("peer_answer_sent", peer_id=peer, session_id=link.session_id,
                                          elapsed_ms=round((time.monotonic() - link.created_at) * 1000))
        else:
            link = self.links.get(peer)
            if link is None or link.session_id != signal.session_id or link.pc.signalingState != "have-local-offer":
                raise ValueError("Answer does not match the pending connection.")
            async with self._negotiation(peer, link):
                await link.pc.setRemoteDescription(backend.make_session_description(signal.sdp, "answer"))

    def status(self, peer: str) -> str:
        link = self.links.get(peer)
        if link is None:
            return "disconnected"
        if link.channel and link.channel.ready.is_set() and not link.channel.closed:
            return "connected"
        # ICE can become connected before SCTP opens the RPC data channel.
        return "connecting" if link.pc.connectionState == "connected" else link.pc.connectionState
