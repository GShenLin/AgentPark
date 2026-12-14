"""Remote clients select the deployment pin only for the built-in HTTPS/WSS endpoint."""
import asyncio
from unittest.mock import AsyncMock

import pytest

from src.peer_network import coordinator_connection as coordinator
from src.peer_network.coordinator_tls import COORDINATOR_SPKI, PinnedCoordinatorConnection, coordinator_pin
from src.providers.curl_transport import CurlHttpTransport, CurlResponse
from src.remote_worker.client import JsonHttpTransport
from src.remote_worker.cloud import CloudRemoteWorker
from src.remote_worker.endpoint import resolve_endpoint
from src.remote_workspace.operations import WorkspaceOperationRegistry


@pytest.mark.parametrize('origin', ['https://203.0.113.10', 'https://example.com'])
def test_cloud_worker_uses_shared_coordinator_tls_policy(tmp_path, origin):
    worker = CloudRemoteWorker(tmp_path, origin, 'test', str(tmp_path), WorkspaceOperationRegistry(), lambda status: None)
    try:
        assert worker.service.coordinator_tls is None
    finally:
        worker.executor.close()


@pytest.mark.parametrize("address", ["203.0.113.10", "203.0.113.10:443", "https://203.0.113.10"])
def test_http_discovery_and_requests_pin_the_coordinator(monkeypatch, address):
    calls = []

    def request(self, **kwargs):
        calls.append(kwargs)
        return CurlResponse(body='{"service":"agentpark-coordinator","remote_protocol":2}', status_code=200)

    monkeypatch.setattr(CurlHttpTransport, 'request', request)
    endpoint = resolve_endpoint(address)
    assert endpoint.kind == 'coordinator'
    assert JsonHttpTransport().post(endpoint.origin, {}, timeout=1)['remote_protocol'] == 2
    assert len(calls) == 2
    assert all(call["pinned_spki_sha256"] == COORDINATOR_SPKI and not call["follow_redirects"] for call in calls)


def test_proxy_and_direct_connections_require_the_same_pin(monkeypatch):
    connection = AsyncMock()
    connect = AsyncMock(side_effect=[ConnectionRefusedError(), connection])
    monkeypatch.setattr(coordinator, 'get_proxy', lambda uri: 'http://127.0.0.1:7890')
    monkeypatch.setattr(coordinator, 'connect', connect)

    async def run():
        async with coordinator.coordinator_connection('wss://203.0.113.10/connect'):
            pass

    asyncio.run(run())
    assert connect.await_count == 2
    assert all(call.kwargs["create_connection"] is PinnedCoordinatorConnection for call in connect.call_args_list)


@pytest.mark.parametrize("url", ["https://203.0.113.10:8443", "https://example.com", "http://203.0.113.10"])
def test_pin_scope(url):
    assert coordinator_pin(url) is None
