import asyncio
import time
from unittest.mock import AsyncMock

from aiortc import RTCConfiguration, RTCPeerConnection

from src.peer_network.candidate_pool import CandidatePool, PreparedTransport, network_addresses


async def ready(pool):
    async with asyncio.timeout(3):
        while pool.available is None:
            await asyncio.sleep(.01)


def test_prepared_transport_accepts_real_offer_and_only_real_data_channel():
    async def scenario():
        configuration = RTCConfiguration(iceServers=[])
        closed = []

        async def dispose(pc):
            closed.append(pc)
            await pc.close()

        pool = CandidatePool(lambda: configuration, dispose)
        worker = asyncio.create_task(pool.run())
        browser = RTCPeerConnection(configuration)
        claimed = None
        try:
            await ready(pool)
            claimed = pool.claim(configuration)
            assert claimed is not None and claimed.signalingState == 'stable'
            assert claimed.sctp.transport.transport.iceGatherer.state == 'completed'
            received = asyncio.Future()
            labels = []

            @claimed.on('datachannel')
            def incoming(channel):
                labels.append(channel.label)
                channel.on('message', lambda value: received.set_result(value))

            outgoing = browser.createDataChannel('agentpark.v1')
            opened = asyncio.Event()
            outgoing.on('open', opened.set)
            await browser.setLocalDescription(await browser.createOffer())
            await claimed.setRemoteDescription(browser.localDescription)
            await claimed.setLocalDescription(await claimed.createAnswer())
            await browser.setRemoteDescription(claimed.localDescription)
            await asyncio.wait_for(opened.wait(), 3)
            outgoing.send('prewarmed transport works')
            assert await asyncio.wait_for(received, 3) == 'prewarmed transport works'
            assert labels == ['agentpark.v1']
            await ready(pool)
            assert pool.available.pc is not claimed
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)
            assert claimed not in closed
            assert pool.available is None
            assert claimed.connectionState == 'connected'
        finally:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)
            await browser.close()
            if claimed:
                await claimed.close()
    asyncio.run(scenario())


def test_pool_never_claims_changed_network_config_or_expired_transport():
    async def scenario():
        from aiortc import RTCIceServer
        configuration = RTCConfiguration(iceServers=[])
        pool = CandidatePool(lambda: configuration, AsyncMock())
        pc = RTCPeerConnection(configuration)
        try:
            pool.available = PreparedTransport(pc, configuration, network_addresses(), time.monotonic())
            assert pool.claim(RTCConfiguration(iceServers=[RTCIceServer('stun:127.0.0.1')])) is None
            pool.available.addresses = ('changed-network',)
            assert pool.claim(configuration) is None
            pool.available.addresses = network_addresses()
            pool.available.created_at -= 60
            assert pool.claim(configuration) is None
            pool.available.created_at = time.monotonic()
            assert pool.claim(configuration) is pc
            assert pool.claim(configuration) is None
        finally:
            await pc.close()
    asyncio.run(scenario())
