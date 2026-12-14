"""Only the locally configured HTTPS/WSS endpoint may use a deployment pin."""
import asyncio
import json
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from src.peer_network import coordinator_connection as coordinator
from src.peer_network.coordinator_tls import PinnedCoordinatorConnection, coordinator_pin
from src.providers.curl_transport import CurlHttpTransport, CurlResponse
from src.remote_worker.client import JsonHttpTransport
from src.remote_worker.cloud import CloudRemoteWorker
from src.remote_worker.endpoint import resolve_endpoint
from src.remote_workspace.operations import WorkspaceOperationRegistry

TEST_PIN = bytes(range(32))


@pytest.fixture(autouse=True)
def deployment_config(tmp_path, monkeypatch):
    monkeypatch.setattr('src.peer_network.coordinator_tls._get_runtime_root', lambda: str(tmp_path))
    config = tmp_path / 'config'
    config.mkdir()
    path = config / 'coordinator-pin.local.json'
    path.write_text(json.dumps({'server_ip': '203.0.113.10', 'spki_sha256': TEST_PIN.hex()}), encoding='utf-8')
    return path


def test_no_pinned_endpoint_in_fresh_install(deployment_config):
    deployment_config.unlink()
    assert coordinator_pin('wss://203.0.113.10/connect') is None


def test_deployment_rebinds_only_the_pinned_endpoint(deployment_config):
    deployment_config.write_text(json.dumps({'server_ip': '192.0.2.17', 'spki_sha256': TEST_PIN.hex()}), encoding='utf-8')
    assert coordinator_pin('https://192.0.2.17') == TEST_PIN
    assert coordinator_pin('wss://192.0.2.17:443/connect') == TEST_PIN
    for url in ('https://203.0.113.10', 'https://192.0.2.17:8443', 'ws://192.0.2.17'):
        assert coordinator_pin(url) is None


def test_invalid_deployment_does_not_fall_back(deployment_config):
    deployment_config.write_text('{"server_ip":"not-an-ip"}', encoding='utf-8')
    with pytest.raises(ValidationError):
        coordinator_pin('https://203.0.113.10')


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
    assert all(call["pinned_spki_sha256"] == TEST_PIN and not call["follow_redirects"] for call in calls)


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
    for call in connect.call_args_list:
        factory = call.kwargs['create_connection']
        assert factory.func is PinnedCoordinatorConnection
        assert factory.keywords == {'expected_host': '203.0.113.10', 'expected_pin': TEST_PIN}


@pytest.mark.parametrize("url", ["https://203.0.113.10:8443", "https://example.com", "http://203.0.113.10"])
def test_pin_scope(url):
    assert coordinator_pin(url) is None
