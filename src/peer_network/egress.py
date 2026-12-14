"""Relay HTTPS over participating device connections while preserving origin TLS."""
import asyncio
from collections import Counter
from dataclasses import dataclass
from ipaddress import ip_address
import logging
import socket

from pydantic import BaseModel, ConfigDict, Field

from src.providers.curl_transport import CurlHttpTransport

from .egress_channel import EgressChannel
from .egress_journal import EgressPriority
from .egress_contract import (
    EGRESS_CHANNEL, EGRESS_LOAD_CHANNEL, HttpsEgressRoute, OPEN_SECONDS, PER_PEER_CAPACITY, TUNNEL_CAPACITY,
    TUNNEL_SECONDS, egress_hostname,
)


LOG = logging.getLogger(__name__)


class EgressUnavailable(OSError):
    """The peer tunnel failed before any request bytes could be sent."""


class EgressLoad(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    inbound: int = Field(ge=0, le=100)
    outbound: int = Field(ge=0, le=100)
    capacity: int = Field(ge=1, le=100)
    model_in_flight: int = Field(ge=0)
    model_queued: int = Field(ge=0)
    device_name: str = Field(default="", max_length=100)


@dataclass(frozen=True)
class EgressDevice:
    peer_id: str
    name: str


async def open_public_tcp(host: str):
    host = egress_hostname(host)
    loop = asyncio.get_running_loop()
    endpoints = await loop.getaddrinfo(host + ".", 443, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP)
    addresses = {}
    for family, _, _, _, addr in endpoints:
        ip = ip_address(addr[0])
        if (not ip.is_global or ip.is_multicast or ip.is_reserved or ip.is_unspecified
                or getattr(ip, "ipv4_mapped", None) is not None):
            raise PermissionError("Peer egress destinations must resolve to public addresses.")
        addresses[(family, str(ip))] = None
    for family, ip in addresses:
        try:
            # Direct/local-DNS connections use the checked numeric address.
            # Like normal curl requests, a configured remote-DNS proxy is
            # trusted to resolve the validated hostname and choose its route.
            return await CurlHttpTransport().open_tcp_tunnel(
                url=f"https://{host}/", address=ip, family=family, connect_timeout=OPEN_SECONDS,
            )
        except OSError as exc:
            LOG.debug("Peer egress TCP connection failed: %s", type(exc).__name__)
    raise EgressUnavailable("The peer could not connect to the upstream host.")


@dataclass
class Tunnel:
    peer: str
    channel: EgressChannel
    direction: str
    host: str = ""
    server: asyncio.Server | None = None
    task: asyncio.Task | None = None

    def close(self) -> None:
        if self.server:
            self.server.close()
        self.channel.close()
        if self.task and self.task is not asyncio.current_task():
            self.task.cancel()


class PeerEgress:
    def __init__(self, service, *, enabled: bool):
        self.service = service
        self.enabled = enabled
        self.tunnels: dict[EgressChannel, Tunnel] = {}
        self.load_channels: set = set()

    def load(self) -> EgressLoad:
        from src.providers.provider_pressure import get_provider_pressure_manager

        counts = Counter(item.direction for item in self.tunnels.values())
        active, queued = get_provider_pressure_manager().current_load()
        return EgressLoad(inbound=counts["inbound"], outbound=counts["outbound"], capacity=TUNNEL_CAPACITY,
                          model_in_flight=active, model_queued=queued,
                          device_name=self.service.store.settings.display_name)

    def allows_cloud_peer(self, peer: str) -> bool:
        service = self.service
        return (self.enabled and service.store.settings.enabled and service.coordinator_connected
                and peer != service.identity.peer_id and service.paired(peer) and service.remote.runtime_device(peer) is not None)

    def permits(self, peer: str) -> bool:
        service = self.service
        link = service.connections.links.get(peer)
        if not self.enabled or peer == service.identity.peer_id or (link and link.portal):
            return False
        if link and link.lan:
            return service.paired(peer, lan=True) and (service.store.settings.enabled or peer in service.store.lan_devices)
        return self.allows_cloud_peer(peer) or (service.paired(peer) and
            service.store.settings.enabled and link is not None and peer in service.store.grants
        )

    def devices(self) -> list[EgressDevice]:
        service = self.service
        peers = dict.fromkeys(service.store.grants)
        peers.update(dict.fromkeys(peer for peer in service.remote.hosts if self.allows_cloud_peer(peer)))
        peers.update(dict.fromkeys(peer for peer in service.connections.links if self.permits(peer)))
        result = []
        for peer in peers:
            grant = service.store.grants.get(peer)
            name = grant.name if grant else service.remote.runtime_device(peer)
            result.append(EgressDevice(peer, name or peer[:12]))
        priorities = service.egress_journal.priorities()
        def rank(device):
            health = priorities.get(device.peer_id, EgressPriority())
            return (-health.priority, service.connections.status(device.peer_id) != "connected",
                    sum(t.peer == device.peer_id for t in self.tunnels.values()),
                    health.consecutive_failures, device.peer_id)
        return sorted(result, key=rank)

    def available(self, peer: str) -> bool:
        return self.permits(peer) and (
            self.service.connections.status(peer) == "connected" or self.allows_cloud_peer(peer)
        )

    def _has_capacity(self, peer: str) -> bool:
        return len(self.tunnels) < TUNNEL_CAPACITY and sum(t.peer == peer for t in self.tunnels.values()) < PER_PEER_CAPACITY

    def _register(self, peer, channel, direction):
        tunnel = Tunnel(peer, EgressChannel(channel), direction)
        self.tunnels[tunnel.channel] = tunnel
        channel.on("close", lambda: self.close(tunnel))
        return tunnel

    def close(self, tunnel: Tunnel) -> None:
        if self.tunnels.pop(tunnel.channel, None) is not None:
            tunnel.close()

    def close_peer(self, peer: str) -> None:
        for tunnel in tuple(self.tunnels.values()):
            if tunnel.peer == peer:
                self.close(tunnel)

    def recheck_access(self) -> None:
        for tunnel in tuple(self.tunnels.values()):
            if not self.permits(tunnel.peer):
                self.close(tunnel)

    async def stop(self):
        tasks = [item.task for item in self.tunnels.values() if item.task is not None]
        for tunnel in tuple(self.tunnels.values()):
            self.close(tunnel)
        for channel in tuple(self.load_channels):
            channel.close()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def accept(self, peer: str, channel) -> None:
        if (not channel.ordered or channel.maxRetransmits is not None or channel.maxPacketLifeTime is not None
                or not self.permits(peer) or not self._has_capacity(peer)):
            channel.close()
            return
        tunnel = self._register(peer, channel, "inbound")
        tunnel.task = asyncio.create_task(self._serve(tunnel))

    def accept_load(self, peer: str, channel) -> None:
        if not self.permits(peer) or len(self.load_channels) >= TUNNEL_CAPACITY:
            channel.close()
            return
        self.load_channels.add(channel)
        timer = asyncio.get_running_loop().call_later(2, channel.close)

        def close():
            timer.cancel()
            self.load_channels.discard(channel)

        def send():
            if channel.readyState == "open" and self.permits(peer):
                channel.send(self.load().model_dump_json())

        channel.on("close", close)
        channel.on("open", send)
        send()

    async def _serve(self, tunnel: Tunnel):
        channel, writer = tunnel.channel, None
        try:
            async with asyncio.timeout(TUNNEL_SECONDS):
                async with asyncio.timeout(OPEN_SECONDS):
                    frame = await channel.read()
                    if not isinstance(frame, str):
                        raise ValueError("Expected a peer egress destination.")
                    tunnel.host = egress_hostname(frame)
                    if not self.permits(tunnel.peer):
                        raise PermissionError("The peer connection no longer participates in egress.")
                    reader, writer = await open_public_tcp(tunnel.host)
                    channel.control("ready")
                await channel.bridge(reader, writer)
                # The origin may still be consuming buffered TLS records.
                await channel.closed.wait()
        except (ValueError, OSError, TimeoutError, ExceptionGroup) as exc:
            LOG.debug("Inbound peer egress ended: %s", type(exc).__name__)
            if writer is None and channel.is_open:
                channel.control("unavailable")
        finally:
            if writer is not None:
                writer.close()
            self.close(tunnel)

    async def load_from(self, peer: str) -> EgressLoad:
        if not self.available(peer):
            raise EgressUnavailable("Peer load is unavailable while disconnected.")
        async with asyncio.timeout(OPEN_SECONDS):
            if self.service.connections.status(peer) != "connected":
                await self.service.connect(peer)
            link = await self.service.connections.wait_connected(peer)
        if not self.permits(peer):
            raise EgressUnavailable("This device no longer participates in egress.")
        channel = EgressChannel(link.pc.createDataChannel(EGRESS_LOAD_CHANNEL, ordered=True), max_text_length=1024)
        try:
            async with asyncio.timeout(2):
                data = await channel.read()
                if not isinstance(data, str):
                    raise ValueError("Invalid peer egress load response.")
                return EgressLoad.model_validate_json(data)
        finally:
            channel.close()

    def candidates(self) -> list[EgressDevice]:
        return [device for device in self.devices()
                if self.available(device.peer_id) and self._has_capacity(device.peer_id)]

    async def open(self, peer: str, host: str) -> tuple[Tunnel, HttpsEgressRoute]:
        tunnel = None
        try:
            async with asyncio.timeout(OPEN_SECONDS):
                if not self.available(peer) or not self._has_capacity(peer):
                    raise EgressUnavailable("The peer egress is unavailable.")
                if self.service.connections.status(peer) != "connected":
                    await self.service.connect(peer)
                link = await self.service.connections.wait_connected(peer)
                if not self.permits(peer) or not self._has_capacity(peer):
                    raise EgressUnavailable("The peer egress is unavailable.")
                channel = link.pc.createDataChannel(EGRESS_CHANNEL, ordered=True)
                tunnel = self._register(peer, channel, "outbound")
                tunnel.host = host
                await tunnel.channel.wait_open()
                tunnel.channel.control(host)
                if await tunnel.channel.read() != "ready":
                    raise EgressUnavailable("The peer rejected or could not open the tunnel.")
                accepted = asyncio.Event()

                def attach(reader, writer):
                    if accepted.is_set() or not tunnel.channel.is_open:
                        writer.close()
                        return
                    accepted.set()
                    tunnel.server.close()
                    tunnel.task = asyncio.create_task(self._relay_local(tunnel, reader, writer))

                tunnel.server = await asyncio.start_server(attach, "127.0.0.1", 0)
                port = tunnel.server.sockets[0].getsockname()[1]
                return tunnel, HttpsEgressRoute(host, port)
        except BaseException as exc:
            if tunnel is not None:
                self.close(tunnel)
            if isinstance(exc, (OSError, ValueError, TimeoutError)):
                raise EgressUnavailable("Unable to establish a device egress tunnel.") from exc
            raise

    async def _relay_local(self, tunnel, reader, writer):
        try:
            async with asyncio.timeout(TUNNEL_SECONDS):
                await tunnel.channel.bridge(reader, writer)
        except (OSError, TimeoutError, ExceptionGroup) as exc:
            LOG.debug("Outbound peer egress ended: %s", type(exc).__name__)
        finally:
            self.close(tunnel)
