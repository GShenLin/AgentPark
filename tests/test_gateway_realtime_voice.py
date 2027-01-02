"""Calling computer contract, including an actual loopback gateway with an isolated account."""
import asyncio
import json
import socket
import threading
import time
from types import SimpleNamespace

import pytest
import uvicorn
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from pydantic import ValidationError

from nodes.agent_voice_schema import VOICE_CONFIG_SCHEMA, materialize_voice_schema
from src.config_loader import ConfigLoader
from src.desktop_capture.contracts import CapturedFrame
from src.provider_auth.credentials import ProviderRequestCredentials
from src.provider_model_discovery import _extract_model_ids
from src.providers.curl_types import CurlResponse, CurlTransportError
from src.providers.gateway_realtime_voice import GatewayRealtimeVoiceProvider, GatewayVoiceEndpoint
from src.providers.voice_provider import VoiceCall
from src.providers.voice_registry import provider_voice_catalog, voice_provider
from src.public_gateway.routes import register_public_gateway_routes
from src.public_gateway.service import PublicGatewayService
from src.voice_settings import VOICE_MODEL, VoiceSettings
from src.web_backend.gateway_voice_discovery import DiscoveryRequest, discover_gateway_voice
from src.web_backend.route_registry import ApiRouteRegistry


BASE = {"type": "openai", "supportmode": ["chat"], "authMode": "api_key", "model": "text",
        "baseUrl": "http://127.0.0.1:7001/v1", "apiKey": "test-gateway-key"}
OFFER = "v=0\r\nm=audio 9 RTP/AVP 0\r\na=client-offer\r\n"
ANSWER = OFFER.replace("client-offer", "vendor-answer")
SETTINGS = VoiceSettings(provider_id="AgentPark")
ROUTE = {"id": VOICE_MODEL, "providerId": "official", "protocols": ["realtime_calls"]}


def test_chat_catalog_is_local_and_only_identifies_candidates(monkeypatch):
    assert provider_voice_catalog(BASE) is None
    assert not GatewayRealtimeVoiceProvider.accepts({**BASE, "authMode": "codex"})
    assert not GatewayRealtimeVoiceProvider.accepts({**BASE, "type": "doubao"})
    providers = {
        "renamed": BASE,
        "unfinished": {**BASE, "apiKey": ""},
        "official": {"type": "openai", "authMode": "codex", "supportmode": ["chat"], "model": "text"},
    }
    monkeypatch.setattr(ConfigLoader, "_load_provider_document", lambda _: (None, None, providers))
    # Keep the fixture independent of official accounts signed in on this workstation.
    monkeypatch.setattr("src.config_loader.build_official_providers", lambda **kw: {})
    monkeypatch.setattr("src.config_loader.get_account", lambda *a, **kw: None)
    monkeypatch.setattr("src.config_loader.get_active_account_id", lambda *a, **kw: None)
    for source in (providers, ConfigLoader().get_provider_catalog()):
        field = materialize_voice_schema(VOICE_CONFIG_SCHEMA, source)["voice_provider_id"]
        assert field["gateway_candidates"] == ["renamed"]
        assert set(field["catalogs"]) == {"official"}
        assert BASE["apiKey"] not in json.dumps(field) and BASE["baseUrl"] not in json.dumps(field)
    assert voice_provider(BASE).delegation and not voice_provider(BASE).server_media


@pytest.fixture
def local_gateway(tmp_path, monkeypatch):
    # A real socket and CurlHttpTransport on the caller side. No real account or external connection.
    simulated = {"type": "openai", "authMode": "codex", "supportmode": ["chat"]}
    providers = {"official": simulated}
    monkeypatch.setattr(ConfigLoader, "get_provider_catalog", lambda self: providers)
    monkeypatch.setattr(ConfigLoader, "get_provider_config", lambda self, name: providers[name])
    monkeypatch.setattr("src.provider_auth.credentials.get_account", lambda *a, **kw: None)
    monkeypatch.setattr("src.config_loader.get_account", lambda *a, **kw: None)
    service = PublicGatewayService(str(tmp_path))
    service.store.update_settings({"enabled": True, "requireApiKey": True, "models": [ROUTE]})
    key = service.store.create_key({"name": "target", "providerId": "official"})
    sent, closed = [], threading.Event()

    def publish(handle, frame, current):
        assert current()
        sent.append(frame.display_id)
        return "exec_" + "b" * 24

    async def create(self, cfg, sdp, context, settings):
        assert cfg["providerId"] == "official" and "apiKey" not in cfg
        assert settings.provider_id == "official" and settings.voice == "marin"
        sent.append((sdp, context))
        return VoiceCall(ANSWER, VOICE_MODEL, self.protocol,
                         screen=SimpleNamespace(publish=publish, close=closed.set))

    monkeypatch.setattr("src.providers.openai_realtime_voice.OpenAIRealtimeVoiceProvider.create_call", create)
    app = FastAPI()
    register_public_gateway_routes(app, service)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        cfg = {**BASE, "baseUrl": f"http://127.0.0.1:{sock.getsockname()[1]}/v1/", "apiKey": key["key"]}
        providers["AgentPark"] = cfg
        server = uvicorn.Server(uvicorn.Config(app, log_level="error", ws="none"))
        worker = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        worker.start()
        try:
            deadline = time.monotonic() + 5
            while not server.started and worker.is_alive() and time.monotonic() < deadline:
                time.sleep(.01)
            assert server.started
            yield SimpleNamespace(config=cfg, store=service.store, sent=sent, closed=closed, key_id=key["id"])
        finally:
            server.should_exit = True
            worker.join(6)
            assert not worker.is_alive()


def test_actual_curl_gateway_discovery_negotiation_screen_and_revocation(local_gateway):
    g = local_gateway
    discovery = DiscoveryRequest(provider_id="AgentPark")
    original = dict(g.config)
    result = asyncio.run(discover_gateway_voice(discovery))["catalog"]
    assert result == GatewayRealtimeVoiceProvider.catalog()
    assert result["models"][0]["id"] == VOICE_MODEL and len(result["models"][0]["voices"]) == 10
    assert g.config == original and not g.sent
    cfg = ConfigLoader()._validate_provider_config("AgentPark", g.config, True)
    provider = voice_provider(cfg)
    call = asyncio.run(provider.create_call(cfg, OFFER, "node-context", SETTINGS))
    assert call.connection() == {"transport": "webrtc", "sdp": ANSWER}
    assert call.protocol == "openai-realtime-v4"
    assert g.sent == [(OFFER, "node-context")]
    frame = CapturedFrame(display_id="primary", captured_at="2026-12-16T10:00:00",
                          width=1200, height=600, image="data:image/jpeg;base64,YWJj")
    assert call.screen.delivery_mode == "data_channel"
    with pytest.raises(RuntimeError, match="截图未发送"):
        call.screen.publish("local", frame, lambda: False)
    frame_id = call.screen.publish("local", frame, lambda: True)
    assert frame_id.startswith("exec_")
    assert call.screen.pop_latest()["frame_id"] == frame_id
    call.screen.close()
    call.screen.close()
    assert g.closed.wait(1)
    g.store.replace_models({"models": []})
    assert asyncio.run(discover_gateway_voice(discovery)) == {"catalog": None}
    with pytest.raises(ValueError, match="未发现"):
        asyncio.run(provider.create_call(cfg, OFFER, "new-context", SETTINGS))
    g.store.delete_key(g.key_id)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(discover_gateway_voice(discovery))
    assert "401" in exc.value.detail
    assert len(g.sent) == 1


def test_text_model_refresh_does_not_promote_voice_routes_to_chat():
    voice = {"id": VOICE_MODEL, "owned_by": "agentpark", "metadata": {"protocols": ["realtime_calls"]}}
    chat = {"id": "text", "owned_by": "agentpark", "metadata": {"protocols": ["chat_completions"]}}
    assert _extract_model_ids({"data": [voice, chat]}, "openai") == ["text"]
    # Only an explicit protocol declaration can exclude a model.
    assert _extract_model_ids({"data": [{"id": VOICE_MODEL}]}, "openai") == [VOICE_MODEL]


def test_discovery_distinguishes_chat_only_and_malformed_gateway_catalogs(monkeypatch):
    cfg = {**BASE, "agentParkRealtime": True}
    monkeypatch.setattr(ConfigLoader, "get_provider_catalog", lambda self: {"shared": cfg})
    monkeypatch.setattr(ConfigLoader, "get_provider_config", lambda self, name: cfg)
    monkeypatch.setattr("src.providers.gateway_realtime_voice.resolve_provider_request_credentials",
                        lambda _: ProviderRequestCredentials(BASE["baseUrl"], {"Authorization": "Bearer test"}))
    model = {"object": "model", "id": VOICE_MODEL, "owned_by": "other"}
    data = [model]

    async def request(self, **kwargs):
        assert kwargs["method"] == "GET" and kwargs["body"] is None and not kwargs["follow_redirects"]
        return CurlResponse(json.dumps({"object": "list", "data": data}), 200)

    monkeypatch.setattr("src.providers.gateway_realtime_voice.CurlHttpTransport.request_async", request)
    selector = DiscoveryRequest(provider_id="shared")
    assert provider_voice_catalog(cfg) is None
    assert asyncio.run(discover_gateway_voice(selector)) == {"catalog": None}
    model["owned_by"] = "agentpark"
    with pytest.raises(HTTPException, match="协议"):
        asyncio.run(discover_gateway_voice(selector))
    model["metadata"] = {"protocols": ["realtime_calls"], "voice": {}}
    with pytest.raises(HTTPException, match="目录"):
        asyncio.run(discover_gateway_voice(selector))
    data.append(dict(model))
    with pytest.raises(HTTPException, match="重复"):
        asyncio.run(discover_gateway_voice(selector))


def test_discovery_only_uses_saved_provider():
    with pytest.raises(ValidationError):
        DiscoveryRequest(provider_id="AgentPark", baseUrl="http://arbitrary.test", apiKey="test")
    with pytest.raises(ValueError, match="API Key"):
        GatewayVoiceEndpoint.from_provider({"type": "openai", "authMode": "codex"})
    with pytest.raises(ValueError, match="网关地址"):
        GatewayVoiceEndpoint.from_provider({**BASE, "baseUrl": "https://name:pw@some.test/v1"})


def test_only_owner_may_probe_a_saved_endpoint(local_gateway, monkeypatch):
    path = "/api/settings/providers/realtime-discovery"
    monkeypatch.setattr(ApiRouteRegistry, "ROUTES", [r for r in ApiRouteRegistry.ROUTES if r[1] == path])
    app = FastAPI()
    windows = SimpleNamespace(focus=lambda: None, status=lambda: None)
    ApiRouteRegistry.register(app, SimpleNamespace(node_windows=windows))
    selector = {"provider_id": "AgentPark"}
    with TestClient(app, client=("192.0.2.1", 12345)) as remote:
        assert remote.post(path, json=selector).status_code == 403
    with TestClient(app, client=("127.0.0.1", 12345)) as owner:
        assert owner.post(path, json={"provider_id": "absent"}).status_code == 404
        assert owner.post(path, json={**selector, "baseUrl": BASE["baseUrl"]}).status_code == 422
        assert owner.post(path, json={"provider_id": "official"}).status_code == 400
        result = owner.post(path, json=selector).raise_for_status().json()
        assert set(result) == {"catalog"} and result["catalog"]["id"] == "agentpark-realtime"
        assert result["catalog"]["models"][0]["id"] == VOICE_MODEL
    assert local_gateway.sent == []


@pytest.mark.parametrize("reply", [
    CurlResponse('{"error":{"message":"test-gateway-key","reason":"realtime_upstream_auth"}}', 502),
    CurlResponse('{"object":"list","data":[]}', 200),
    CurlResponse('{"object":"list","data":[{"id":"' + VOICE_MODEL + '","owned_by":"other"}]}', 200),
    CurlResponse('redirect', 302),
    CurlResponse('not-json', 200),
    CurlTransportError("test-gateway-key"),
])
def test_bad_discovery_does_not_leak_secret_or_send_context(monkeypatch, reply):
    urls = []

    async def request(self, **kwargs):
        assert kwargs["follow_redirects"] is False and kwargs["body"] is None
        urls.append(kwargs["url"])
        if isinstance(reply, Exception):
            raise reply
        return reply

    monkeypatch.setattr("src.providers.gateway_realtime_voice.resolve_provider_request_credentials",
                        lambda config: ProviderRequestCredentials(BASE["baseUrl"], {"Authorization": "Bearer test-gateway-key"}))
    monkeypatch.setattr("src.providers.gateway_realtime_voice.CurlHttpTransport.request_async", request)
    with pytest.raises(ValueError) as exc:
        asyncio.run(voice_provider(BASE).create_call(BASE, OFFER, "private", SETTINGS))
    assert "test-gateway-key" not in str(exc.value)
    if isinstance(reply, CurlResponse) and reply.status_code == 502:
        assert "官方账号" in str(exc.value)
    assert urls == [BASE["baseUrl"] + "/models"]
