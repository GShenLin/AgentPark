"""Publishing an account for chat never implicitly publishes its voice service."""
from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.encoders import jsonable_encoder
from fastapi.testclient import TestClient

from src.providers.openai_realtime_voice import OpenAIRealtimeVoiceProvider
from src.public_gateway.protocols import REALTIME_PROTOCOL
from src.public_gateway.routes import register_public_gateway_routes
from src.public_gateway.service import PublicGatewayService
from src.public_gateway.store import GatewayRouteError
from src.voice_settings import VOICE_MODEL


def route(provider="official"):
    return {"id": VOICE_MODEL, "providerId": provider, "protocols": [REALTIME_PROTOCOL], "enabled": True}


@pytest.fixture
def publication(tmp_path, monkeypatch):
    official = {"type": "openai", "model": "text", "authMode": "codex", "supportmode": ["chat"]}
    providers = {
        "official": official,
        "second": {**official, "authMode": "oauth"},
        "key": {**official, "authMode": "api_key", "baseUrl": "https://example.test/v1", "apiKey": "test"},
        "third-party": {**official, "authMode": "oauth", "authProvider": "kimi"},
    }
    monkeypatch.setattr("src.public_gateway.store.ConfigLoader.get_provider_catalog", lambda _: providers)
    monkeypatch.setattr("src.public_gateway.store.ConfigLoader.get_provider_config", lambda _, name: providers[name])
    service = PublicGatewayService(str(tmp_path))
    app = FastAPI()
    register_public_gateway_routes(app, service)
    with TestClient(app) as client:
        yield service, client, providers


def test_available_for_publication_only_on_official_oauth(publication):
    service, _, _ = publication
    providers = {item["id"]: item for item in service.settings()["providers"]}
    for source in ("official", "second"):
        assert providers[source]["realtimeModel"] == VOICE_MODEL
        assert REALTIME_PROTOCOL not in providers[source]["protocols"]
    for source in ("third-party", "key"):
        assert "realtimeModel" not in providers[source]
        with pytest.raises(ValueError, match="does not support"):
            service.replace_models({"models": [route(source)]})
    assert service.models()["data"] == []


def test_discovery_excludes_anonymous_and_non_matching_keys_even_when_gateway_is_open(publication):
    service, client, _ = publication
    chat = {"id": "text", "providerId": "official", "protocols": ["responses"], "enabled": True}
    service.update_settings({"enabled": True, "requireApiKey": False, "models": [chat, route()]})
    key = service.create_key({"name": "test", "providerId": "official"})["created"]["key"]
    for headers in ({}, {"Authorization": "Bearer invalid"}):
        only_chat, = client.get("/v1/models", headers=headers).json()["data"]
        assert only_chat["id"] == "text" and "voice" not in only_chat["metadata"]
    assert service.models("second")["data"] == []
    client.headers["Authorization"] = f"Bearer {key}"
    chat_entry, voice_entry = client.get("/v1/models").json()["data"]
    assert chat_entry == only_chat
    assert voice_entry["id"] == VOICE_MODEL
    assert voice_entry["metadata"] == {
        "protocols": [REALTIME_PROTOCOL],
        "providerId": "official",
        "voice": jsonable_encoder(OpenAIRealtimeVoiceProvider.catalog()),
    }
    assert key not in str(voice_entry)
    assert service.store.resolve_model(VOICE_MODEL, REALTIME_PROTOCOL, "official")[0] == route()
    with pytest.raises(GatewayRouteError, match="does not enable"):
        service.store.resolve_model(VOICE_MODEL, "responses", "official")
    with pytest.raises(ValueError, match="WebRTC"):
        service.test({"model": VOICE_MODEL, "protocol": REALTIME_PROTOCOL})


def test_only_the_fixed_voice_model_may_be_published_as_its_own_route(publication):
    service, _, _ = publication
    for wrong in ({"id": "text"}, {"protocols": ["responses", REALTIME_PROTOCOL]}):
        with pytest.raises(ValueError, match="separate route"):
            service.replace_models({"models": [{**route(), **wrong}]})
    assert service.models()["data"] == []


def test_discovery_honors_ambiguity_and_provider_changes(publication):
    service, _, providers = publication
    service.replace_models({"models": [route(), route("second")]})
    assert service.models()["data"] == []
    assert service.models("second")["data"][0]["id"] == VOICE_MODEL
    service.replace_models({"models": [route(), {**route("second"), "enabled": False}]})
    assert service.models()["data"][0]["metadata"]["providerId"] == "official"
    providers["official"]["authMode"] = "api_key"
    assert service.models()["data"] == []
    with pytest.raises(ValueError, match="does not support"):
        service.store.resolve_model(VOICE_MODEL, REALTIME_PROTOCOL, "official")
    del providers["official"]
    assert service.models()["data"] == []
