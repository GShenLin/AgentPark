import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from src.peer_network import service as service_module
from src.peer_network.identity import DeviceIdentity
from src.peer_network.portal_auth import SESSION_SECONDS
from src.peer_network.service import PeerNetworkService


@pytest.mark.parametrize('remote_expiry_offset', [-600, 60, SESSION_SECONDS + 3600])
def test_portal_ticket_ignores_remote_wall_clock_and_expires_by_local_monotonic_clock(
    tmp_path, monkeypatch, remote_expiry_offset
):
    now_wall = int(time.time())
    mono = [1000.0]
    monkeypatch.setattr(service_module, 'time', SimpleNamespace(time=lambda: now_wall, monotonic=lambda: mono[0]))

    async def scenario():
        endpoint = PeerNetworkService(tmp_path, None)
        endpoint.board_dispatch = AsyncMock()
        endpoint.connections.accept = AsyncMock()
        coordinator = DeviceIdentity(Ed25519PrivateKey.generate())
        browser = DeviceIdentity(Ed25519PrivateKey.generate())
        endpoint.coordinator_public_key = coordinator.public_key
        body = dict(
            browser_id=browser.peer_id,
            target=endpoint.identity.peer_id,
            session_id='a' * 32,
            expires_at=max(1, now_wall + remote_expiry_offset),
        )
        packet = {
            'ticket': {**body, 'signature': coordinator.sign(body)},
            'signal': browser.signal('offer', endpoint.identity.peer_id, 'a' * 32, 'sdp'),
        }
        await endpoint.accept_portal(packet)
        endpoint.connections.accept.assert_awaited_once()
        assert not endpoint.portal_ticket_expired(browser.peer_id)

        mono[0] += SESSION_SECONDS - 1
        assert not endpoint.portal_ticket_expired(browser.peer_id)
        mono[0] += 1
        assert endpoint.portal_ticket_expired(browser.peer_id)

    asyncio.run(scenario())
