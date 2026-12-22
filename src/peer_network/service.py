from __future__ import annotations

import asyncio
import json
import logging
import random
import ssl
import time
import uuid
from pathlib import Path

from pydantic import TypeAdapter
from websockets.protocol import State
from src.runtime_supervision import runtime_supervisor

from .connections import PeerConnections
from .contracts import NetworkSettings, PeerCall, PeerGrant, PortalTicket, PersonalPortalTicket, WorkspacePortalTicket
from .identity import DeviceIdentity, peer_id, verify, verify_signal, SIGNAL_TTL_SECONDS
from .store import PeerStore
from .ice import IceLease
from .remote_peers import RemotePeers
from .egress import PeerEgress
from .egress_journal import EgressJournal
from .portal_ice import PORTAL_SIGNAL, PortalFailure
from .portal_auth import SESSION_SECONDS
from .coordinator_connection import coordinator_connection, failure_summary
from .coordinator_session import CoordinatorSession
from .diagnostics import record_failure
from .device_chat import DeviceChat
from .device_chat_contracts import CHAT_PROTOCOL
from .device_installation import ACCOUNT_PROTOCOLS, AccountId, DeviceInstallation
from .cloud_pairing import CloudPairing
from .lan_pairing import LanPairing
from .lan import LanPeers
from .lan_contracts import LanAddress
from .rtc_backend import get_rtc_backend


LOGGER = logging.getLogger(__name__)
PORTAL_TICKET = TypeAdapter(WorkspacePortalTicket | PersonalPortalTicket | PortalTicket)


class PeerNetworkService:
    def __init__(self, root: Path, dispatch, *, coordinator_tls: ssl.SSLContext | None = None,
                 device_chat: bool = False, egress_enabled: bool = True):
        self.coordinator_tls = coordinator_tls
        self.store = PeerStore(root)
        self.installation = DeviceInstallation.load(root)
        self.identity = DeviceIdentity.load(root / "identity.json")
        self.chat = DeviceChat(self, root / "device-chat.sqlite3") if device_chat else None
        self.dispatch = dispatch
        self.connections = PeerConnections(self)
        self.lan = LanPeers(self)
        self.lan_pairs = LanPairing(self)
        self.cloud_pairs = CloudPairing(self)
        self.errors: dict[str, str] = {}
        self.coordinator_error = ""
        self.enrollment_state = "disconnected"
        self.socket = None
        self.task: asyncio.Task | None = None
        self.send_lock = asyncio.Lock()
        self.coordinator_public_key = ""
        self.portal_tickets: dict[str, PortalTicket] = {}
        self.portal_ticket_deadlines: dict[str, float] = {}
        self.board_dispatch = None
        self.ice_lease: IceLease | None = None
        self.remote = RemotePeers(self)
        self.egress = PeerEgress(self, enabled=egress_enabled)
        self.egress_journal = EgressJournal(root / "egress.sqlite3")
        self.event_loop = None

    def paired(self, peer, *, lan=False):
        return self.cloud_pairs.linked(peer) or (lan and self.lan_pairs.linked(peer))

    def workspace_grant(self, peer: str) -> PeerGrant | None:
        grant = self.store.grants.get(peer)
        if grant is None and self.cloud_pairs.linked(peer):
            grant = PeerGrant(peer_id=peer, name=self.cloud_pairs.devices[peer].name)
        return grant

    @property
    def device_account_id(self) -> str | None:
        return self.installation.account_ids.get(self.store.settings.signaling_url)

    async def start(self) -> None:
        self.event_loop = asyncio.get_running_loop()
        self.lan.start()
        if self.store.settings.enabled and self.task is None:
            get_rtc_backend().ensure_available()
            self.task = asyncio.create_task(self.run(), name="agentpark-peer-network")

    async def stop(self) -> None:
        await self._stop_coordinator()
        await self.lan.stop()
        await self.remote.close_lan()
        await self.egress.stop()
        await self.connections.close()

    async def _stop_coordinator(self) -> None:
        if self.task:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
            self.task = None
        self.cloud_pairs.detached_links.clear()
        self.portal_tickets.clear()
        self.portal_ticket_deadlines.clear()
        self.ice_lease = None
        self.remote.reset()
        if self.chat:
            self.chat.reset()

    async def configure(self, settings: NetworkSettings) -> None:
        if settings.enabled:
            if not settings.signaling_url:
                raise ValueError("请填写授权服务器地址。")
            get_rtc_backend().ensure_available()
        await self._stop_coordinator()
        await self.connections.close(cloud_only=True)
        self.enrollment_state = "disconnected"
        self.store.settings = settings
        self.store.save()
        self.egress.recheck_access()
        self.coordinator_error = ""
        await self.start()

    async def grant(self, grant: PeerGrant) -> None:
        if grant.peer_id == self.identity.peer_id:
            raise ValueError("Cannot pair this device with itself.")
        if grant.peer_id not in self.store.grants and len(self.store.grants) >= 100:
            raise ValueError("At most 100 paired devices are supported.")
        self.store.replace_peers({**self.store.grants, grant.peer_id: grant}, self.store.lan_devices)

    async def revoke(self, peer: str) -> None:
        async with self.lan.mutations:
            if self.workspace_grant(peer) is None:
                raise KeyError("Device is not paired.")
            if self.cloud_pairs.linked(peer):
                from .pairing import PairAction
                await self.cloud_pairs.command(PairAction(target=peer, action="remove"))
            grants = dict(self.store.grants)
            devices = dict(self.store.lan_devices)
            self.lan_pairs.unlink(peer)
            grants.pop(peer, None)
            devices.pop(peer, None)
            self.store.replace_peers(grants, devices)
            await self.lan.cancel(peer)
            self.remote.discard_lan_host(peer)
            self.egress.close_peer(peer)
            async with self.connections.serialized(peer):
                await self.connections.remove(peer)
            self.errors.pop(peer, None)

    async def add_lan(self, address: LanAddress) -> None:
        await self.lan.add(address)

    async def send_signal(self, kind: str, peer: str, session: str, sdp: str = "", *, coordinator) -> None:
        async with asyncio.timeout(10):
            async with self.send_lock:
                if not self.coordinator_connected or coordinator is not self.socket:
                    raise ConnectionError("The negotiation's coordinator connection has ended.")
                await coordinator.send(json.dumps(self.identity.signal(kind, peer, session, sdp)))

    async def connect(self, peer: str) -> None:
        device = self.store.lan_devices.get(peer)
        if device is not None:
            await self.lan.connect(device)
            return
        pending_lan = self.lan.outgoing.get(peer)
        if pending_lan is not None:
            await asyncio.shield(pending_lan)
            return
        async with self.connections.serialized(peer):
            await self.connections.connect(peer)

    async def report_portal_failure(self, peer: str, session_id: str, *, timed_out: bool, coordinator) -> None:
        body = dict(kind="board_failure", target=peer, session_id=session_id,
                    public_key=self.identity.public_key, expires_at=int(time.time()) + SIGNAL_TTL_SECONDS,
                    code="negotiation_timeout" if timed_out else "negotiation_failed")
        failure = PortalFailure(**body, signature=self.identity.sign(body))
        async with asyncio.timeout(10):
            async with self.send_lock:
                if not self.coordinator_connected or coordinator is not self.socket:
                    raise ConnectionError("The failed Board's coordinator connection has ended.")
                await coordinator.send(failure.model_dump_json())

    def portal_ticket_expired(self, browser: str) -> bool:
        ticket = self.portal_tickets.get(browser)
        if ticket is None:
            return True
        deadline = self.portal_ticket_deadlines.get(browser)
        if deadline is not None:
            return deadline <= time.monotonic()
        return ticket.expires_at <= time.time()

    def clear_portal_ticket(self, browser: str) -> None:
        self.portal_tickets.pop(browser, None)
        self.portal_ticket_deadlines.pop(browser, None)

    async def accept_portal(self, packet: dict) -> None:
        if not self.store.settings.portal_board or self.board_dispatch is None:
            raise PermissionError("Cloud Board access is disabled on this device.")
        ticket = PORTAL_TICKET.validate_python(packet["ticket"])
        verify(self.coordinator_public_key, ticket.signature, ticket.model_dump(exclude={"signature"}, exclude_none=True))
        signal = PORTAL_SIGNAL.validate_python(packet["signal"])
        browser = verify_signal(signal, self.identity.peer_id)
        if ticket.target != self.identity.peer_id or ticket.browser_id != browser or ticket.session_id != signal.session_id:
            raise ValueError("Portal ticket is not bound to this browser and device session.")
        if ticket.expires_at <= 0 or signal.kind not in {"offer", "ice_candidate"}:
            raise ValueError("Portal access has expired.")
        self.portal_tickets[browser] = ticket
        if browser not in self.portal_ticket_deadlines or signal.kind == "offer":
            self.portal_ticket_deadlines[browser] = time.monotonic() + SESSION_SECONDS
        await self.connections.accept(packet["signal"], portal=True)

    async def dispatch_portal(self, browser: str, call: PeerCall) -> dict:
        ticket = self.portal_tickets.get(browser)
        if not self.store.settings.portal_board or ticket is None or self.portal_ticket_expired(browser):
            raise PermissionError("Cloud Board session expired or was revoked.")
        if call.operation != "board_http" or call.http is None:
            raise PermissionError("Browser sessions can only access Board APIs.")
        if isinstance(ticket, PersonalPortalTicket):
            return await self.board_dispatch(browser, call.http, personal_account=ticket.personal_account,
                                             read_only=ticket.read_only is True)
        if isinstance(ticket, WorkspacePortalTicket):
            return await self.board_dispatch(browser, call.http, workspace_grant=ticket.workspace_grant)
        return await self.board_dispatch(browser, call.http)

    async def call(self, peer: str, call: PeerCall) -> dict:
        if call.operation == "device_chat":
            raise PermissionError("Device chat messages must use the durable device chat outbox.")
        if self.workspace_grant(peer) is None:
            raise PermissionError("Device is not paired.")
        # A paired device can be online in the directory before its data channel opens.
        # Only establish a connection for the Board's initial access check, never replay writes.
        if (call.operation == "board_http" and call.http is not None
                and call.http.method == "GET" and call.http.path == "/api/access/status"
                and self.connections.status(peer) != "connected"):
            if not self.paired(peer, lan=True):
                raise PermissionError("Device is not paired.")
            await self.connect(peer)
            await self.connections.wait_connected(peer)
            if self.workspace_grant(peer) is None or not self.paired(peer, lan=True):
                raise PermissionError("Device is no longer paired.")
        link = self.connections.links.get(peer)
        if not link or not link.channel or self.connections.status(peer) != "connected":
            raise ConnectionError("Device is not connected. Connect it before sending requests.")
        return await link.channel.call(call)

    @property
    def coordinator_connected(self) -> bool:
        return self.socket is not None and self.socket.state is State.OPEN

    def status(self) -> dict:
        grants = dict(self.store.grants)
        for row in self.cloud_pairs.devices.values():
            if row.state == "linked":
                grants.setdefault(row.peer_id, PeerGrant(peer_id=row.peer_id, name=row.name))
        return {"cloud_pairing": [r.model_dump() for r in self.cloud_pairs.devices.values()],
                "lan_pairing": [r.model_dump(exclude={"address"}) for r in self.lan_pairs.rows.values()],
                "pairing_ready": self.cloud_pairs.ready,
                "peer_id": self.identity.peer_id, "settings": self.store.public_settings(),
                "coordinator_connected": self.coordinator_connected, "error": self.coordinator_error,
                "enrollment_state": self.enrollment_state, "portal_board": self.store.settings.portal_board,
                "device_name": self.store.settings.display_name,
                "peers": [{**grant.model_dump(), "state": self.connections.status(peer),
                           "paired": self.paired(peer, lan=True), "has_grant": peer in self.store.grants,
                           "error": self.errors.get(peer, ""),
                           "lan": self.store.lan_devices[peer].model_dump(exclude={"peer_id"})
                           if peer in self.store.lan_devices else None}
                          for peer, grant in grants.items()]}

    async def run(self) -> None:
        delay = 1
        while True:
            generation = uuid.uuid4().hex
            connected_at = None
            try:
                settings = self.store.settings
                runtime_supervisor.record("peer_coordinator_connecting", generation=generation,
                                          peer_id=self.identity.peer_id)
                async with coordinator_connection(settings.signaling_url, tls=self.coordinator_tls,
                                                  chat_protocol=CHAT_PROTOCOL if self.chat else None) as socket:
                    challenge = json.loads(await asyncio.wait_for(socket.recv(), 10))
                    if set(challenge) != {"kind", "challenge"} or challenge["kind"] != "challenge":
                        raise ValueError("Invalid coordinator challenge.")
                    metadata = {"display_name": settings.display_name, "portal_board": settings.portal_board, "stun_urls": settings.stun_urls}
                    account_enabled = socket.subprotocol in ACCOUNT_PROTOCOLS
                    if account_enabled:
                        metadata["installed_at_ms"] = self.installation.installed_at_ms
                    await socket.send(json.dumps({"public_key": self.identity.public_key, **metadata,
                                                 "signature": self.identity.sign({"challenge": challenge["challenge"], **metadata})}))
                    ready = json.loads(await asyncio.wait_for(socket.recv(), 10))
                    if ready.get("kind") == "enrollment":
                        if set(ready) != {"kind", "state", "peer_id"} or ready["peer_id"] != self.identity.peer_id or ready["state"] != "rejected":
                            raise ValueError("Invalid device enrollment response.")
                        self.enrollment_state = ready["state"]
                        self.coordinator_error = ""
                        await self.connections.close(cloud_only=True)
                        self.portal_tickets.clear()
                        self.portal_ticket_deadlines.clear()
                        await socket.close()
                        await asyncio.sleep(30)
                        continue
                    ready_fields = {"kind", "peer_id", "coordinator_public_key", "ice"}
                    if account_enabled:
                        ready_fields.add("device_account_id")
                    if set(ready) != ready_fields or ready["kind"] != "ready" or ready["peer_id"] != self.identity.peer_id:
                        raise ValueError("Coordinator identity acknowledgement is invalid.")
                    peer_id(ready["coordinator_public_key"])
                    self.coordinator_public_key = ready["coordinator_public_key"]
                    self.ice_lease = IceLease.model_validate(ready["ice"])
                    self.ice_lease.require_fresh()
                    if account_enabled:
                        account_id = TypeAdapter(AccountId).validate_python(ready["device_account_id"], strict=True)
                        self.installation = self.installation.with_account(self.store.root, settings.signaling_url, account_id)
                    self.socket = socket
                    self.remote.reset()
                    self.enrollment_state = "approved"
                    self.coordinator_error = ""
                    connected_at = time.monotonic()
                    runtime_supervisor.record("peer_coordinator_connected", generation=generation,
                                              peer_id=self.identity.peer_id)
                    await socket.send(json.dumps({"kind": "pairing_subscribe"}))
                    await CoordinatorSession(self, socket, generation).run()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.enrollment_state = "disconnected"
                if isinstance(exc, ssl.SSLCertVerificationError):
                    self.coordinator_error = "服务器 TLS 证书不受本机信任，请改用公网可信域名，或配置根证书 / coordinator-pin.local.json。"
                else:
                    self.coordinator_error = "设备连接已断开，正在自动重连。"
                record_failure("peer_coordinator_disconnected", exc, generation=generation,
                               peer_id=self.identity.peer_id)
                LOGGER.warning("Peer coordinator connection failed: %s", failure_summary(exc))
            finally:
                self.socket = None
                # Personal grants can be revoked while the device is disconnected.
                for browser, ticket in list(self.portal_tickets.items()):
                    if isinstance(ticket, PersonalPortalTicket):
                        self.clear_portal_ticket(browser)
                        async with self.connections.serialized(browser):
                            await self.connections.remove(browser)
                await self.cloud_pairs.clear()
                self.remote.reset()
                if self.chat:
                    self.chat.reset()
                if self.enrollment_state == "approved":
                    self.enrollment_state = "disconnected"
            # Stable connections reset the backoff; short-lived flapping doesn't.
            if connected_at is not None and time.monotonic() - connected_at >= 60:
                delay = 1
            retry_delay = random.uniform(delay / 2, delay)
            runtime_supervisor.record("peer_coordinator_retry_scheduled", generation=generation,
                                      retry_seconds=round(retry_delay, 3))
            # Existing authenticated data channels survive coordinator interruptions.
            await asyncio.sleep(retry_delay)
            delay = min(delay * 2, 30)
