"""Exercise the public voice boundary with local keys and a simulated vendor."""
import json
import re
import threading
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.provider_auth.codex_oauth import CodexOAuthError
from src.provider_auth.credentials import ProviderRequestCredentials
from src.providers.curl_types import CurlResponse
from src.public_gateway.routes import register_public_gateway_routes
from src.public_gateway.service import PublicGatewayService
from src.voice_settings import VOICE_MODEL


OFFER = {
    "model": VOICE_MODEL, "voice": "marin", "context": "private-context",
    "sdp": "v=0\r\nm=audio 9 RTP/AVP 0\r\na=private-offer\r\n",
}
ANSWER = "v=0\r\nm=audio 9 RTP/AVP 0\r\na=private-answer\r\n"
ITEM_ID = "exec_" + "a" * 24
FRAME = {
    "display_id": "display", "captured_at": "2026-12-16T10:00:00", "width": 640, "height": 360,
    "image": "data:image/jpeg;base64,YWJj",
}
ROUTE = {"id": VOICE_MODEL, "providerId": "official", "protocols": ["realtime_calls"]}
CALLS, SCREEN, END = ("/v1/realtime/" + path for path in ("calls", "screen", "end"))


@pytest.fixture
def gateway(tmp_path, monkeypatch):
    config = {"type": "openai", "authMode": "codex", "supportmode": ["chat"], "model": "text-model"}
    providers = {"official": config, "other": dict(config)}
    monkeypatch.setattr("src.public_gateway.store.ConfigLoader.get_provider_config", lambda _, name: providers[name])
    monkeypatch.setattr("src.public_gateway.store.ConfigLoader.get_provider_catalog", lambda _: providers)
    service = PublicGatewayService(str(tmp_path))
    store = service.store
    store.update_settings({"enabled": True, "requireApiKey": False, "models": [ROUTE]})
    key = store.create_key({"name": "voice"})
    sent, images, closed = [], [], threading.Event()

    def authorize(config):
        assert config["providerId"] == "official"
        return ProviderRequestCredentials("https://chatgpt.com/backend-api/codex",
                                          {"Authorization": "Bearer vendor-secret"})

    async def upstream(self, **kwargs):
        sent.append(kwargs)
        return CurlResponse(ANSWER, 201, {"location": "/v1/realtime/calls/rtc_private"})

    def publish(self, session_id, frame, current):
        assert current()
        images.append((session_id, frame))
        return ITEM_ID

    monkeypatch.setattr("src.providers.openai_realtime_voice.resolve_provider_request_credentials", authorize)
    monkeypatch.setattr("src.providers.openai_realtime_voice.CurlHttpTransport.request_async", upstream)
    monkeypatch.setattr("src.providers.openai_realtime_screen.DataChannelVoiceScreen.delivery_mode", "server")
    monkeypatch.setattr("src.providers.openai_realtime_screen.DataChannelVoiceScreen.publish", publish)
    monkeypatch.setattr("src.providers.openai_realtime_screen.DataChannelVoiceScreen.close", lambda _: closed.set())
    app = FastAPI()
    register_public_gateway_routes(app, service)
    with TestClient(app) as client:
        client.headers["Authorization"] = "Bearer " + key["key"]
        yield SimpleNamespace(client=client, service=service, store=store, sent=sent, key=key, images=images, closed=closed,
                              log=tmp_path / ".runtime" / "public-gateway-access.log")


def start(gateway):
    response = gateway.client.post(CALLS, json=OFFER)
    assert response.status_code == 201, response.text
    assert response.headers["cache-control"] == "no-store"
    answer = response.json()
    handle = answer.pop("session_id")
    assert re.fullmatch("[0-9a-f]{32}", handle)
    assert answer == {"sdp": ANSWER, "model": VOICE_MODEL, "protocol": "openai-realtime-v4"}
    return {"session_id": handle}


def test_gateway_owns_authorization_and_never_logs_media_or_handle(gateway):
    g = gateway
    session = start(g)
    upstream, = g.sent
    assert upstream["url"] == "https://api.openai.com/v1/realtime/calls"
    assert upstream["headers"]["Authorization"] == "Bearer vendor-secret"
    assert upstream["follow_redirects"] is False
    wire = upstream["body"].decode()
    assert OFFER["sdp"] in wire and VOICE_MODEL in wire and "private-context" in wire
    assert g.key["key"] not in wire
    assert g.client.post(SCREEN, json={**session, "frame": FRAME}).json() == {"item_id": ITEM_ID}
    assert g.images[0][0] == session["session_id"] and g.images[0][1].model_dump() == FRAME
    for _ in range(2):
        assert g.client.post(END, json=session).json() == {"closed": True}
    assert g.closed.is_set()
    assert g.client.post(SCREEN, json={**session, "frame": FRAME}).status_code == 404
    log = g.log.read_text(encoding="utf-8")
    for value in [session["session_id"], g.key["key"], "vendor-secret", "rtc_private", FRAME["image"],
                  "private-context", "private-offer", "private-answer"]:
        assert value not in log
    rows = [json.loads(line) for line in log.splitlines()]
    assert any(row.get("providerId") == "official" and row.get("keyId") == g.key["id"]
               and row.get("status") == 201 and row.get("publicModel") == VOICE_MODEL for row in rows)


def test_even_open_gateway_requires_valid_voice_key_and_assigned_route(gateway):
    g = gateway
    del g.client.headers["Authorization"]
    for path in (CALLS, SCREEN, END):
        assert g.client.post(path, content="bad JSON").status_code == 401
    g.client.headers["x-api-key"] = "invalid-key"
    assert g.client.post(CALLS, json=OFFER).status_code == 401
    g.client.headers["x-api-key"] = g.store.create_key({"name": "limited", "providerId": "other"})["key"]
    assert g.client.post(CALLS, json=OFFER).status_code == 404
    g.client.headers["x-api-key"] = g.key["key"]
    g.store.replace_models({"models": [{**ROUTE, "enabled": False}]})
    assert g.client.post(CALLS, json=OFFER).status_code == 503
    assert not g.sent


@pytest.mark.parametrize("invalid", [
    {"model": "not-published"}, {"voice": "unknown"}, {"sdp": "not-an-offer"},
    {"context": 123}, {"provider_id": "other"}, {"tools": []}, {"session": {"type": "realtime"}},
    {"url": "https://example.invalid/"}, {"session_id": "do-not-log"},
])
def test_invalid_offer_never_reaches_provider_or_echoes_content(gateway, invalid):
    response = gateway.client.post(CALLS, json={**OFFER, **invalid})
    assert response.status_code in (400, 404)
    assert "private-context" not in response.text and "private-offer" not in response.text
    assert not gateway.sent


def test_cross_key_reassignment_and_revocation_block_screens(gateway):
    g = gateway
    session = start(g)
    screen = {**session, "frame": FRAME}
    other = g.store.create_key({"name": "other"})["key"]
    headers = {"Authorization": "Bearer " + other}
    assert g.client.post(SCREEN, json=screen, headers=headers).status_code == 404
    assert g.client.post(END, json=session, headers=headers).status_code == 404
    assert not g.closed.is_set()
    g.store.update_key(g.key["id"], {"providerId": "other"})
    assert g.client.post(SCREEN, json=screen).status_code == 404
    g.store.update_key(g.key["id"], {"providerId": None})
    g.store.replace_models({"models": [{**ROUTE, "providerId": "other"}]})
    assert g.client.post(SCREEN, json=screen).status_code == 404
    g.store.replace_models({"models": [ROUTE]})
    g.store.delete_key(g.key["id"])
    assert g.client.post(SCREEN, json=screen).status_code == 401
    assert not g.images


def test_expiry_closes_idle_sideband(gateway, monkeypatch):
    monkeypatch.setattr("src.public_gateway.realtime._LEASE_SECONDS", 0.02)
    session = start(gateway)
    assert gateway.closed.wait(2)
    assert gateway.client.post(SCREEN, json={**session, "frame": FRAME}).status_code == 404


def test_close_failure_is_reported_and_handle_still_retired(gateway, monkeypatch):
    def fail(self):
        raise RuntimeError("vendor-secret")

    monkeypatch.setattr("src.providers.openai_realtime_screen.DataChannelVoiceScreen.close", fail)
    session = start(gateway)
    response = gateway.client.post(END, json=session)
    assert response.status_code == 502 and response.json()["error"]["reason"] == "realtime_close_failed"
    assert "vendor-secret" not in response.text
    assert gateway.client.post(SCREEN, json={**session, "frame": FRAME}).status_code == 404


def test_shutdown_closes_live_screen(gateway):
    app = FastAPI()
    register_public_gateway_routes(app, gateway.service)
    with TestClient(app) as client:
        client.headers.update(gateway.client.headers)
        assert client.post(CALLS, json=OFFER).status_code == 201
        assert not gateway.closed.is_set()
    assert gateway.closed.is_set()


def test_invalid_frame_or_oversized_body_is_not_forwarded(gateway, monkeypatch):
    session = start(gateway)
    frame = {**FRAME, "image": "file:///private.jpg"}
    response = gateway.client.post(SCREEN, json={**session, "frame": frame})
    assert response.status_code == 400
    assert session["session_id"] not in response.text and "private.jpg" not in response.text
    monkeypatch.setattr("src.public_gateway.realtime._MAX_BODY", 10)
    assert gateway.client.post(SCREEN, json={**session, "frame": FRAME}).status_code == 413
    assert not gateway.images


@pytest.mark.parametrize(("upstream", "status", "reason"), [
    (401, 502, "realtime_upstream_auth"), (403, 502, "realtime_upstream_auth"),
    (429, 429, "realtime_rate_limited"), (503, 503, "realtime_upstream_unavailable"),
    (400, 502, "realtime_upstream_error"),
])
def test_gateway_never_forwards_untrusted_vendor_error_bodies(gateway, monkeypatch, upstream, status, reason):
    async def error(self, **kwargs):
        return CurlResponse('{"error":{"message":"vendor-secret private-context"}}', upstream)

    monkeypatch.setattr("src.providers.openai_realtime_voice.CurlHttpTransport.request_async", error)
    response = gateway.client.post(CALLS, json=OFFER)
    assert response.status_code == status
    assert response.json()["error"]["reason"] == reason
    assert response.headers["x-request-id"]
    log = gateway.log.read_text(encoding="utf-8")
    assert json.loads(log.splitlines()[-1])["upstreamStatus"] == upstream
    for secret in ("private-context", "vendor-secret"):
        assert secret not in response.text and secret not in log


@pytest.mark.parametrize(("exc", "status", "reason"), [
    (CodexOAuthError("vendor-secret"), 502, "realtime_upstream_auth"),
    (TimeoutError("vendor-secret"), 504, "upstream_timeout"),
])
def test_credential_errors_and_timeout_do_not_leak_details(gateway, monkeypatch, exc, status, reason):
    def fail(config):
        raise exc

    monkeypatch.setattr("src.providers.openai_realtime_voice.resolve_provider_request_credentials", fail)
    response = gateway.client.post(CALLS, json=OFFER)
    assert response.status_code == status
    assert response.json()["error"]["reason"] == reason
    assert "vendor-secret" not in response.text and "vendor-secret" not in gateway.log.read_text(encoding="utf-8")
