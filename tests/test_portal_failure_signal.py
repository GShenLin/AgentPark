import asyncio
import time
from unittest.mock import AsyncMock

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from src.peer_network.enrollment import DeviceAdmissions
from src.peer_network.identity import DeviceIdentity, verify_signal
from src.peer_network.portal_ice import PortalFailure
from src.peer_network.signaling import create_signaling_app
from src.peer_network.coordinator_session import CoordinatorSession, PeerInbox
from src.peer_network.service import PeerNetworkService
from tests.test_peer_portal import BASE, PASSWORD, register_device


@pytest.mark.parametrize('wrong_session', [False, True])
def test_coordinator_routes_only_signed_failure_for_bound_session(wrong_session):
    device = DeviceIdentity(Ed25519PrivateKey.generate())
    browser = DeviceIdentity(Ed25519PrivateKey.generate())
    admissions = DeviceAdmissions()
    app = create_signaling_app(portal_password=PASSWORD, admissions=admissions)
    with TestClient(app, base_url=BASE) as client:
        client.post('/portal/api/login', headers={'origin': BASE}, json={'password': PASSWORD})
        with client.websocket_connect('/connect') as ws:
            register_device(ws, device)
            with client.websocket_connect('ws://127.0.0.1/portal/connect', headers={'origin': BASE}) as page:
                challenge = page.receive_json()['challenge']
                page.send_json({'public_key': browser.public_key, 'signature': browser.sign({'challenge': challenge})})
                assert page.receive_json()['kind'] == 'ready'
                page.send_json(browser.signal('offer', device.peer_id, 'a' * 32, 'test-sdp'))
                assert ws.receive_json()['kind'] == 'portal_signal'
                body = dict(kind='board_failure', target=browser.peer_id, session_id=('b' if wrong_session else 'a') * 32,
                            public_key=device.public_key, expires_at=int(time.time()) + 60, code='negotiation_failed')
                failure = PortalFailure(**body, signature=device.sign(body))
                ws.send_json(failure.model_dump())
                if wrong_session:
                    with pytest.raises(WebSocketDisconnect):
                        ws.receive_json()
                else:
                    packet = page.receive_json()
                    assert packet == {'kind': 'signal', 'signal': failure.model_dump()}
                    assert verify_signal(PortalFailure.model_validate(packet['signal']), browser.peer_id) == device.peer_id


def test_device_reports_failure_once_then_discards_remaining_candidates(tmp_path):
    async def scenario():
        endpoint = PeerNetworkService(tmp_path, None)
        endpoint.accept_portal = AsyncMock(side_effect=TimeoutError())
        endpoint.report_portal_failure = AsyncMock()
        endpoint.connections.remove = AsyncMock()
        session = CoordinatorSession(endpoint, None, 'test')
        inbox = PeerInbox()
        session.inboxes['browser'] = inbox
        for _ in range(3):
            inbox.queue.put_nowait(('portal_signal', {'signal': {'session_id': 'a' * 32}}))
        await session.work('browser', inbox)
        endpoint.accept_portal.assert_awaited_once()
        endpoint.report_portal_failure.assert_awaited_once_with('browser', 'a' * 32, timed_out=True, coordinator=None)
        endpoint.connections.remove.assert_awaited_once_with('browser')
        session.submit('browser', 'portal_signal', {'signal': {'session_id': 'a' * 32}})
        assert 'browser' not in session.inboxes
    asyncio.run(scenario())
