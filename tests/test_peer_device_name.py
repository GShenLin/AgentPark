import asyncio
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from src.peer_network.contracts import DeviceSetup
from src.peer_network.service import PeerNetworkService
from src.peer_network.store import PeerStore
from src.web_backend.mobile_api import MobileApiDomain
from src.web_backend.peer_api import PeerApiDomain


def test_device_name_defaults_to_hostname(monkeypatch):
    monkeypatch.setattr('src.peer_network.contracts.socket.gethostname', lambda: 'MY-PC')
    assert DeviceSetup().display_name == 'MY-PC'
    assert DeviceSetup().connection_settings().display_name == 'MY-PC'


@pytest.mark.parametrize('enabled', [False, True])
def test_new_device_defaults_and_saved_settings_are_distinct(tmp_path, enabled):
    store = PeerStore(tmp_path)
    assert store.settings.enabled is False
    assert store.settings.server_ip == ''
    assert store.settings.signaling_url == ''
    assert store.settings.stun_urls == []
    store.settings = DeviceSetup(enabled=enabled, server_ip='192.0.2.10').connection_settings()
    store.save()
    assert PeerStore(tmp_path).settings == store.settings


def test_fresh_peer_service_starts_lan_without_starting_coordinator(tmp_path):
    async def scenario():
        service = PeerNetworkService(tmp_path, None)
        await service.start()
        try:
            assert service.task is None
            assert service.lan.task is not None
            assert not service.coordinator_connected
        finally:
            await service.stop()

    asyncio.run(scenario())


@pytest.mark.parametrize('value', ['', '   ', 'x' * 101])
def test_invalid_device_name_is_rejected(value):
    with pytest.raises(ValidationError):
        DeviceSetup(display_name=value)


def test_renaming_persists_without_changing_device_identity(tmp_path):
    service = PeerNetworkService(tmp_path, None)
    identity = service.identity.peer_id
    settings = DeviceSetup(enabled=False, server_ip='203.0.113.10', display_name='  我的工作电脑  ')
    asyncio.run(service.configure(settings.connection_settings()))
    assert service.status()['device_name'] == '我的工作电脑'
    assert service.status()['settings']['display_name'] == '我的工作电脑'
    reloaded = PeerNetworkService(tmp_path, None)
    assert reloaded.identity.peer_id == identity
    assert PeerStore(tmp_path).public_settings()['display_name'] == '我的工作电脑'

    peer_api = PeerApiDomain(None)
    peer_api._service = reloaded
    mobile_api = MobileApiDomain(SimpleNamespace(peer_api=peer_api))
    assert mobile_api.list_mobile_pcs()['pcs'][0]['name'] == '我的工作电脑'
