"""One pre-gathered RTC transport, using only aiortc's public interfaces.

No SDP, peer identity or authorization is reused. Claiming transfers ownership;
the ordinary ICE connectivity checks still validate every selected route.
"""
from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from typing import Awaitable, Callable

from src.runtime_supervision import runtime_supervisor
from .rtc_backend import get_rtc_backend

POOL_MAX_AGE = 20.0
GATHER_TIMEOUT = 15.0


def network_addresses() -> tuple[str, ...]:
    return get_rtc_backend().host_addresses()


@dataclass
class PreparedTransport:
    pc: object
    configuration: object
    addresses: tuple[str, ...]
    created_at: float


class CandidatePool:
    def __init__(self, configuration: Callable[[], object],
                 dispose: Callable[[object], Awaitable[None]]):
        self.configuration = configuration
        self.dispose = dispose
        self.available: PreparedTransport | None = None
        self.changed = asyncio.Event()

    def claim(self, configuration: object) -> object | None:
        if not get_rtc_backend().supports_candidate_pool:
            return None
        prepared = self.available
        if prepared is None:
            return None
        self.changed.set()
        if (prepared.configuration != configuration
                or prepared.addresses != network_addresses()
                or time.monotonic() - prepared.created_at >= POOL_MAX_AGE):
            return None
        self.available = None
        runtime_supervisor.record("peer_candidate_pool_claimed")
        return prepared.pc

    async def run(self) -> None:
        backend = get_rtc_backend()
        if not backend.supports_candidate_pool:
            # Native WebRTC stacks (e.g. Android libwebrtc) manage ICE gathering in C++.
            await asyncio.Future()
            return
        preparing: object | None = None
        try:
            while True:
                self.changed.clear()
                configuration = self.configuration()
                addresses = network_addresses()
                started = time.monotonic()
                preparing = backend.create_peer_connection(configuration)
                # Creating then closing an out-of-band channel initializes SCTP
                # and ICE without sending DCEP or reserving a live stream ID.
                bootstrap = preparing.createDataChannel("ice-pool", negotiated=True, id=65534)
                bootstrap.close()
                assert preparing.sctp is not None
                async with asyncio.timeout(GATHER_TIMEOUT):
                    await preparing.sctp.transport.transport.iceGatherer.gather()
                stale = self.available
                self.available = PreparedTransport(preparing, configuration, addresses, started)
                preparing = None  # Ownership is now held by the slot or its claimant.
                self.changed.clear()
                if stale is not None:
                    await self.dispose(stale.pc)
                runtime_supervisor.record("peer_candidate_pool_ready",
                                          elapsed_ms=round((time.monotonic() - started) * 1000))
                # Renew halfway through the validity window. The previous slot
                # remains claimable during gathering; at most one ready and one
                # gathering transport exist. Expiry is still checked at claim.
                remaining = max(0, POOL_MAX_AGE / 2 - (time.monotonic() - started))
                try:
                    async with asyncio.timeout(remaining):
                        await self.changed.wait()
                except TimeoutError:
                    pass  # Explicit pool expiry, never a negotiation fallback.
        finally:
            if preparing is not None:
                await self.dispose(preparing)
            if self.available is not None:
                stale, self.available = self.available, None
                await self.dispose(stale.pc)
