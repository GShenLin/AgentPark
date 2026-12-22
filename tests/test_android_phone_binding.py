import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from src.android_runtime import _phone_binding_code
from src.peer_network.contracts import DeviceSetup
from src.peer_network.identity import DeviceIdentity
from src.peer_network.portal_sign_in import BindingCode


def test_phone_login_uses_installation_identity_and_preserves_network_settings():
    device = DeviceIdentity(Ed25519PrivateKey.generate())
    coordinator = DeviceIdentity(Ed25519PrivateKey.generate())
    settings = DeviceSetup(server_ip="192.0.2.10", display_name="Test phone").connection_settings()
    service = SimpleNamespace(identity=device, coordinator_public_key=coordinator.public_key,
                              store=SimpleNamespace(settings=settings), configure=AsyncMock(),
                              coordinator_connected=True, enrollment_state="approved")
    with pytest.raises(ValueError, match="服务器不同"):
        asyncio.run(_phone_binding_code(service, "192.0.2.8"))
    service.configure.assert_not_awaited()
    code = asyncio.run(_phone_binding_code(service, settings.server_ip))
    service.configure.assert_awaited_once_with(settings.model_copy(update={"enabled": True}))
    peer, _ = BindingCode.verify(code, coordinator.peer_id, time.time())
    assert peer == device.peer_id


def test_phone_login_enables_cloud_for_the_explicit_server_on_a_fresh_install():
    device = DeviceIdentity(Ed25519PrivateKey.generate())
    coordinator = DeviceIdentity(Ed25519PrivateKey.generate())
    settings = DeviceSetup(display_name="Test phone").connection_settings()
    service = SimpleNamespace(identity=device, coordinator_public_key=coordinator.public_key,
                              store=SimpleNamespace(settings=settings), configure=AsyncMock(),
                              coordinator_connected=True, enrollment_state="approved")
    code = asyncio.run(_phone_binding_code(service, "192.0.2.8"))
    service.configure.assert_awaited_once_with(
        DeviceSetup(enabled=True, server_ip="192.0.2.8", display_name="Test phone").connection_settings())
    peer, _ = BindingCode.verify(code, coordinator.peer_id, time.time())
    assert peer == device.peer_id


def test_phone_login_accepts_domain_host_and_normalizes_case():
    device = DeviceIdentity(Ed25519PrivateKey.generate())
    coordinator = DeviceIdentity(Ed25519PrivateKey.generate())
    settings = DeviceSetup(display_name="Test phone").connection_settings()
    service = SimpleNamespace(identity=device, coordinator_public_key=coordinator.public_key,
                              store=SimpleNamespace(settings=settings), configure=AsyncMock(),
                              coordinator_connected=True, enrollment_state="approved")
    code = asyncio.run(_phone_binding_code(service, "Coord.Example.COM"))
    service.configure.assert_awaited_once_with(
        DeviceSetup(enabled=True, server_ip="coord.example.com", display_name="Test phone").connection_settings())
    peer, _ = BindingCode.verify(code, coordinator.peer_id, time.time())
    assert peer == device.peer_id
