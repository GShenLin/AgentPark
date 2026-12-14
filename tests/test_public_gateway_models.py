from __future__ import annotations

import copy
import json
from datetime import datetime
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.cli_provider_runtime.contracts import CanonicalResult
from src.public_gateway.access_log import PublicGatewayAccessLog
from src.public_gateway.routes import register_public_gateway_routes
from src.public_gateway.service import PublicGatewayService
from src.web_backend.access_api import AccessApiDomain
from src.web_backend.public_gateway_api import PublicGatewayApiDomain
from src.web_backend.route_registry import ApiRouteRegistry


PROTOCOLS = ["responses", "chat_completions", "messages"]
ENDPOINTS = ["/v1/responses", "/v1/chat/completions", "/v1/messages"]


@pytest.fixture
def gateway_models(tmp_path, monkeypatch):
    providers = {
        name: {
            "type": "openai", "model": f"upstream-{name}", "supportmode": ["chat"],
            "authMode": "api_key", "baseUrl": "https://example.invalid/v1", "apiKey": "unused",
        }
        for name in ("alpha", "beta")
    }
    monkeypatch.setattr("src.public_gateway.store.ConfigLoader.get_provider_catalog", lambda _self: providers)
    monkeypatch.setattr("src.public_gateway.store.ConfigLoader.get_provider_config", lambda _self, name: dict(providers[name]))
    providers["beta"]["authAccountId"] = "abcdef123456"
    service = PublicGatewayService(str(tmp_path))
    domain = PublicGatewayApiDomain()
    domain.service = service
    app = FastAPI()
    core = SimpleNamespace(public_gateway_api=domain)
    for method, path, resolver in ApiRouteRegistry.ROUTES:
        if path.startswith("/api/gateway") and path != "/api/gateway/egress":
            getattr(app, method)(path)(resolver(core))
    register_public_gateway_routes(app, service)
    client = TestClient(app)
    key = service.create_key({"name": "multi-model test"})["created"]["key"]
    client.headers["Authorization"] = f"Bearer {key}"
    models = [
        {"id": "public/alpha", "providerId": "alpha", "protocols": PROTOCOLS, "enabled": True},
        {"id": "public/beta", "providerId": "beta", "protocols": PROTOCOLS, "enabled": True},
        {"id": "public/alpha-second", "providerId": "alpha", "protocols": PROTOCOLS, "enabled": True},
    ]
    calls = []

    class Adapter:
        def __init__(self, config):
            self.config = config

        def complete(self, request):
            calls.append((self.config, request))
            return CanonicalResult(response_id="resp_test", text=f"ready:{request.model}", input_tokens=3, output_tokens=2)

        def stream(self, request, **_kwargs):
            calls.append((self.config, request))
            yield b'event: response.created\ndata: {"type":"response.created","response":{"id":"resp_test"}}\n\n'
            delta = {"type": "response.output_text.delta", "delta": f"ready:{request.model}"}
            yield f"event: response.output_text.delta\ndata: {json.dumps(delta)}\n\n".encode()
            yield b'event: response.completed\ndata: {"type":"response.completed","response":{"id":"resp_test","usage":{"input_tokens":3,"output_tokens":2}}}\n\n'

    monkeypatch.setattr("src.cli_provider_runtime.gateway_dispatch.create_chat_adapter", Adapter)
    return client, service, models, calls


def request_body(model_id, protocol, stream=False):
    if protocol == "responses":
        return {"model": model_id, "input": "ready?", "stream": stream}
    return {"model": model_id, "messages": [{"role": "user", "content": "ready?"}], "max_tokens": 32, "stream": stream}


def test_billing_api_is_owner_only_and_validates_the_period(tmp_path, monkeypatch):
    paths = {"/api/gateway/billing", "/api/gateway/billing/tasks", "/api/gateway/usage/{date_text}"}
    monkeypatch.setattr(ApiRouteRegistry, "ROUTES", [route for route in ApiRouteRegistry.ROUTES if route[1] in paths])
    domain = PublicGatewayApiDomain()
    peer = SimpleNamespace(identity=SimpleNamespace(peer_id="test-peer"),
                           store=SimpleNamespace(settings=SimpleNamespace(display_name="工作室电脑"), lan_devices={}), chat=None)
    domain.service = PublicGatewayService(str(tmp_path), peer_service=lambda: peer)
    app = FastAPI()
    ApiRouteRegistry.register(app, SimpleNamespace(
        public_gateway_api=domain, node_windows=SimpleNamespace(focus=lambda: None, status=lambda: None),
    ))

    with TestClient(app, client=("192.0.2.10", 12345)) as remote:
        assert remote.get("/api/gateway/billing").status_code == 403
        assert remote.get("/api/gateway/billing/tasks", params={"day": "2024-02-29"}).status_code == 403
        assert remote.get("/api/gateway/billing", params={"breakdown": "account_device"}).status_code == 403
        assert remote.get("/api/gateway/usage/2024-02-01").status_code == 403
    with TestClient(app, client=("127.0.0.1", 12345)) as local:
        billing = local.get("/api/gateway/billing", params={"month": "2024-02"}).raise_for_status().json()
        assert [day["date"] for day in billing["days"]][::28] == ["2024-02-01", "2024-02-29"]
        assert billing["totals"]["totalTokens"] == 0
        account, = billing["accounts"]
        assert (account["id"], account["deviceName"]) == ("device:test-peer", "工作室电脑")
        peer.store.settings.display_name = "工作室主机"
        renamed, = local.get("/api/gateway/usage/2024-02-01", params={"breakdown": "device"}).raise_for_status().json()["groups"]
        assert (renamed["id"], renamed["deviceName"]) == (account["id"], "工作室主机")
        assert local.get("/api/gateway/billing", params={"month": "2024-2"}).status_code == 400
        assert local.get("/api/gateway/billing", params={"breakdown": "invalid"}).status_code == 422
        combined = local.get("/api/gateway/billing", params={"month": "2024-02", "breakdown": "account_device"}).raise_for_status().json()
        assert combined["providerAccounts"] == combined["records"] == combined["unavailableDevices"] == []
        assert [device["id"] for device in combined["accounts"]] == ["device:test-peer"]
        assert combined["days"][-1]["date"] == "2024-02-29"
        assert local.get("/api/gateway/billing/tasks", params={"day": "2024-02-29"}).raise_for_status().json() == {
            "date": "2024-02-29", "records": [], "taskTitles": {}, "unavailableDevices": [],
        }

        memory = tmp_path / "memories"
        archive = memory / "graph" / "node" / "sessions" / "session" / "archive" / "2024-02-29"
        archive.mkdir(parents=True)
        request_record = {"id": "message", "role": "user", "trace_id": "trace-1", "created_at": "2024-02-29T12:00:00",
                          "parts": [{"type": "text", "text": "核对每日账单"}]}
        (archive / "messages.jsonl").write_text(json.dumps(request_record) + "\n", encoding="utf-8")
        monkeypatch.setattr("src.web_backend.billing_task_titles.get_memories_root", lambda: str(memory))
        domain.service.usage_store.record_completed(
            request_id="agent:trace-1:1", client_ip="127.0.0.1", model_id="gpt", protocol="responses",
            usage={"total_tokens": 43}, source="agent_node", recorded_at=datetime(2024, 2, 29, 12),
        )
        task_day = local.get("/api/gateway/billing/tasks", params={"day": "2024-02-29"}).raise_for_status().json()
        assert task_day["taskTitles"] == {"agent:trace-1": "核对每日账单"}
        assert [(row["taskId"], row["totalTokens"]) for row in task_day["records"]] == [("agent:trace-1", 43)]


def test_recent_access_is_available_to_registered_nondevelopers(tmp_path, monkeypatch):
    monkeypatch.setattr("src.access_policy.get_workspace_root", lambda: str(tmp_path))
    path = "/api/gateway/access"
    monkeypatch.setattr(ApiRouteRegistry, "ROUTES", [route for route in ApiRouteRegistry.ROUTES if route[1] == path])
    PublicGatewayAccessLog(str(tmp_path)).record("request_completed", requestId="req_test", status=200)
    domain = PublicGatewayApiDomain()
    domain.service = PublicGatewayService(str(tmp_path))
    core = SimpleNamespace(
        public_gateway_api=domain,
        access_api=AccessApiDomain(),
        node_windows=SimpleNamespace(focus=lambda: None, status=lambda: None),
    )
    app = FastAPI()
    ApiRouteRegistry.register(app, core)

    with TestClient(app, client=("192.0.2.10", 12345)) as remote:
        assert remote.get(path).status_code == 401
        response = remote.get(path, headers={"X-AgentPark-Client-Id": "browser-1", "X-AgentPark-Username": "Alice"})
        assert response.status_code == 200
        assert response.json()["requests"][0]["requestId"] == "req_test"

    with TestClient(app, client=("127.0.0.1", 12345)) as local:
        assert local.get(path).json() == response.json()


@pytest.mark.parametrize("stream", [False, True])
def test_saved_multiple_models_route_each_provider_account_and_protocol(gateway_models, stream):
    client, service, models, calls = gateway_models
    saved = client.put("/api/gateway/models", json={"models": models})
    assert saved.status_code == 200
    assert saved.json()["models"] == models
    assert client.get("/api/gateway").json()["models"] == models
    assert PublicGatewayService(service.workspace_root).settings()["models"] == models
    listed = client.get("/v1/models")
    assert listed.status_code == 200
    assert [item["id"] for item in listed.json()["data"]] == [model["id"] for model in models]

    for model in models:
        for protocol, endpoint in zip(PROTOCOLS, ENDPOINTS):
            response = client.post(endpoint, json=request_body(model["id"], protocol, stream))
            assert response.status_code == 200, response.text
            assert f"ready:{model['id']}" in response.text
            config, request = calls[-1]
            assert config["model"] == request.model == model["id"]
            assert config.get("authAccountId") == service.store._resolve_source_config(model["providerId"]).get("authAccountId")
            if stream:
                assert response.headers["content-type"].startswith("text/event-stream")
            else:
                assert response.json()["model"] == model["id"]
    assert len(calls) == 9
    # Both IDs share alpha's connection, but neither uses alpha's default model.
    alpha_calls = [call for call in calls if call[0]["model"] in ("public/alpha", "public/alpha-second")]
    assert {call[1].model for call in alpha_calls} == {"public/alpha", "public/alpha-second"}
    assert all(call[0]["baseUrl"] == "https://example.invalid/v1" for call in alpha_calls)
    assert service.store._resolve_source_config("alpha")["model"] == "upstream-alpha"

    for model in models:
        for protocol in PROTOCOLS:
            result = client.post("/api/gateway/test", json={"model": model["id"], "protocol": protocol})
            assert result.status_code == 200
            assert result.json()["ok"] is True
            assert result.json()["model"] == model["id"]
            assert calls[-1][0].get("authAccountId") == service.store._resolve_source_config(model["providerId"]).get("authAccountId")
            assert calls[-1][1].model == model["id"]
    assert len(calls) == 18


def test_gateway_uses_updated_provider_account_even_with_a_legacy_pin(gateway_models, monkeypatch):
    client, service, models, calls = gateway_models
    model = models[1]
    legacy = {**service.store.load_config(), "models": [{**model, "accountId": "111111111111"}]}
    service.store._write_json(service.store.config_path, legacy)
    assert client.get("/api/gateway").json()["models"] == [model]
    provider = service.store._resolve_source_config("beta")
    monkeypatch.setattr(service.store, "_resolve_source_config", lambda _name: dict(provider))
    for account_id in ("abcdef123456", "222222222222"):
        provider["authAccountId"] = account_id
        response = client.post("/v1/responses", json=request_body(model["id"], "responses"))
        assert response.status_code == 200
        assert calls[-1][0]["authAccountId"] == account_id
        assert service.route_metadata("responses", model["id"])["accountId"] == account_id


def test_edit_remove_disable_and_clear_do_not_mix_models(gateway_models):
    client, _service, models, calls = gateway_models
    assert client.put("/api/gateway/models", json={"models": models}).status_code == 200
    changed = copy.deepcopy(models)
    changed[0]["id"] = "public/renamed"
    changed[0]["protocols"] = ["responses"]
    changed[1]["enabled"] = False
    changed.pop(2)
    assert client.put("/api/gateway/models", json={"models": changed}).json()["models"] == changed
    assert [item["id"] for item in client.get("/v1/models").json()["data"]] == ["public/renamed"]
    for model_id, status in [("public/alpha", 404), ("public/alpha-second", 404), ("public/beta", 503)]:
        assert client.post("/v1/responses", json=request_body(model_id, "responses")).status_code == status
    assert client.post("/v1/chat/completions", json=request_body("public/renamed", "chat_completions")).status_code == 400
    assert calls == []
    assert client.post("/v1/responses", json=request_body("public/renamed", "responses")).status_code == 200
    assert calls[-1][0]["model"] == "public/renamed"
    assert client.put("/api/gateway/models", json={"models": []}).json()["models"] == []
    assert client.get("/v1/models").json()["data"] == []


@pytest.mark.parametrize("invalid", [
    {"id": "public/alpha"},
    {"id": "bad id"},
    {"providerId": "missing-provider"},
    {"protocols": []},
    {"protocols": ["images_generations"]},
    {"enabled": "yes"},
])
def test_invalid_later_row_does_not_partially_save(gateway_models, invalid):
    client, service, models, _calls = gateway_models
    assert client.put("/api/gateway/models", json={"models": models}).status_code == 200
    before = open(service.store.config_path, encoding="utf-8").read()
    changed = copy.deepcopy(models)
    changed[0]["protocols"] = ["messages"]
    changed[-1].update(invalid)
    response = client.put("/api/gateway/models", json={"models": changed})
    assert response.status_code in (400, 404)
    assert open(service.store.config_path, encoding="utf-8").read() == before
    assert client.get("/api/gateway").json()["models"] == models


@pytest.mark.parametrize("payload", [{}, {"models": None}, {"models": {}}, {"models": "public/alpha"}, {"models": [None]}])
def test_models_payload_requires_an_array_of_model_objects(gateway_models, payload):
    client, _service, _models, _calls = gateway_models
    assert client.put("/api/gateway/models", json=payload).status_code == 400


def test_unified_save_persists_options_and_all_models_together(gateway_models):
    client, service, models, _calls = gateway_models
    payload = {"enabled": False, "requireApiKey": False, "models": models}
    response = client.put("/api/gateway", json=payload)
    assert response.status_code == 200
    for name, value in payload.items():
        assert response.json()[name] == value
    reopened = PublicGatewayService(service.workspace_root).settings()
    assert reopened["enabled"] is False
    assert reopened["requireApiKey"] is False
    assert reopened["models"] == models
    assert len(reopened["keys"]) == 1
    # Enable the saved list, then exercise both model IDs sharing one Provider.
    payload["enabled"] = True
    assert client.put("/api/gateway", json=payload).status_code == 200
    for model in models:
        response = client.post("/v1/responses", json=request_body(model["id"], "responses"))
        assert response.status_code == 200
        assert response.json()["model"] == model["id"]


@pytest.mark.parametrize("invalid", [
    {"id": "bad id"}, {"id": "public/alpha"}, {"providerId": "unknown"},
    {"protocols": []},
])
def test_unified_save_rejects_all_changes_if_one_model_is_invalid(gateway_models, invalid):
    client, service, models, _calls = gateway_models
    initial = {"enabled": True, "requireApiKey": True, "models": models}
    assert client.put("/api/gateway", json=initial).status_code == 200
    with open(service.store.config_path, encoding="utf-8") as handle:
        before = handle.read()
    changed = copy.deepcopy(models)
    changed[-1].update(invalid)
    response = client.put("/api/gateway", json={"enabled": False, "requireApiKey": False, "models": changed})
    assert response.status_code in (400, 404)
    with open(service.store.config_path, encoding="utf-8") as handle:
        assert handle.read() == before
    snapshot = client.get("/api/gateway").json()
    for name, value in initial.items():
        assert snapshot[name] == value


@pytest.mark.parametrize("payload", [
    {"enabled": False, "requireApiKey": True},
    {"enabled": "false", "requireApiKey": True, "models": []},
    {"enabled": False, "models": []},
    {"enabled": False, "requireApiKey": None, "models": []},
])
def test_unified_save_requires_complete_typed_configuration(gateway_models, payload):
    client, _service, _models, _calls = gateway_models
    assert client.put("/api/gateway", json=payload).status_code == 400


def test_duplicate_model_routes_by_key_and_does_not_fall_back(gateway_models):
    client, service, models, calls = gateway_models
    models[1]["id"] = models[0]["id"]
    assert client.put("/api/gateway/models", json={"models": models}).status_code == 200
    request = request_body(models[0]["id"], "responses")
    request.update(input="prompt not included in diagnostics", stream=False, max_output_tokens=128)
    denied = client.post("/v1/responses", json=request)
    assert denied.status_code == 400
    latest = client.get("/api/gateway/access").json()["requests"][0]
    assert latest["requestId"] == denied.headers["x-request-id"]
    assert latest["reason"] == "provider_assignment_required"
    assert latest["requestParameters"] == {
        "model": {"type": "string"}, "input": {"type": "string"}, "stream": False, "max_output_tokens": 128,
    }
    with open(service.workspace_root + "/.runtime/public-gateway-access.log", encoding="utf-8") as handle:
        assert "prompt not included in diagnostics" not in handle.read()
    assert [item["id"] for item in client.get("/v1/models").json()["data"]] == ["public/alpha-second"]
    assert calls == []

    first = service.store.list_keys()[0]
    response = client.patch(f"/api/gateway/keys/{first['id']}", json={"providerId": "alpha"})
    assert response.status_code == 200
    assert response.json()["keys"][0]["providerId"] == "alpha"
    second = service.create_key({"name": "second client", "providerId": "beta"})["created"]
    second_headers = {"Authorization": f"Bearer {second['key']}"}

    for headers, provider in [({}, "alpha"), (second_headers, "beta")]:
        result = client.post("/v1/responses", json=request, headers=headers)
        assert result.status_code == 200
        assert (calls[-1][0].get("authAccountId") is not None) == (provider == "beta")
        data = client.get("/v1/models", headers=headers).json()["data"]
        assert {item["metadata"]["providerId"] for item in data} == {provider}

    result = client.post("/v1/responses", json=request_body("public/alpha-second", "responses"), headers=second_headers)
    assert result.status_code == 404
    assert len(calls) == 2
    assert client.patch(f"/api/gateway/keys/{first['id']}", json={"providerId": "unknown"}).status_code == 400


def test_access_log_identifies_client_for_validation_and_transport_failures(gateway_models, monkeypatch):
    from src.cli_provider_runtime.http_transport import UpstreamTransportError

    client, service, models, _calls = gateway_models
    assert client.put("/api/gateway/models", json={"models": models}).status_code == 200
    result = client.post("/v1/responses", content="{", headers={"Content-Type": "application/json"})
    assert result.status_code == 422
    malformed_id = result.headers["x-request-id"]

    def unavailable(*args):
        raise UpstreamTransportError("Could not resolve host: sensitive-hostname")

    monkeypatch.setattr("src.public_gateway.service.dispatch_responses", unavailable)
    result = client.post("/v1/responses", json=request_body(models[0]["id"], "responses"))
    assert result.status_code == 502
    failure_id = result.headers["x-request-id"]
    recent = {entry["requestId"]: entry for entry in client.get("/api/gateway/access").json()["requests"]}
    assert recent[malformed_id]["keyName"] == "multi-model test"
    assert recent[malformed_id]["status"] == 422
    assert recent[failure_id]["reason"] == "upstream_dns_error"
    assert recent[failure_id]["providerId"] == "alpha"
    assert recent[failure_id]["event"] == "request_failed"
    assert recent[failure_id]["keyId"] == service.store.list_keys()[0]["id"]
    with open(service.workspace_root + "/.runtime/public-gateway-access.log", encoding="utf-8") as handle:
        assert "sensitive-hostname" not in handle.read()


@pytest.mark.parametrize(("frame", "expected"), [
    (
        b'event: error\ndata: {"code":"invalid_request_error","param":"tools[0].type",'
        b'"message":"secret sk-example-key and private prompt","request_id":"req_test",'
        b'"sequence_number":4}\n\n',
        {"eventType": "error", "code": "invalid_request_error", "parameter": "tools[0].type",
         "upstreamRequestId": "req_test", "sequenceNumber": 4},
    ),
    (
        b'event: response.failed\ndata: {"type":"response.failed","response":'
        b'{"error":{"code":"rate_limit_exceeded","type":"rate_limit_error",'
        b'"param":"apg_secret","message":"private prompt"}}}\n\n',
        {"eventType": "response.failed", "code": "rate_limit_exceeded", "errorType": "rate_limit_error"},
    ),
    (
        b'event: response.incomplete\ndata: {"type":"response.incomplete","response":'
        b'{"incomplete_details":{"reason":"max_output_tokens"}}}',
        {"eventType": "response.incomplete", "incompleteReason": "max_output_tokens"},
    ),
])
def test_access_log_keeps_structured_upstream_stream_error(gateway_models, monkeypatch, frame, expected):
    from src.cli_provider_runtime.gateway_dispatch import GatewayDispatchResult

    client, service, models, _calls = gateway_models
    assert client.put("/api/gateway/models", json={"models": models}).status_code == 200

    def dispatch(_config, _payload):
        frames = iter([
            b'event: response.created\ndata: {"type":"response.created","response":{"id":"resp_test"}}\n\n',
            frame[:25],
            frame[25:],
        ])
        return GatewayDispatchResult(status=200, content_type="text/event-stream", stream=frames)

    monkeypatch.setattr("src.public_gateway.service.dispatch_responses", dispatch)
    response = client.post("/v1/responses", json=request_body(models[0]["id"], "responses", stream=True))
    assert response.status_code == 200
    assert frame in response.content
    entry = client.get("/api/gateway/access").json()["requests"][0]
    assert entry["requestId"] == response.headers["x-request-id"]
    assert entry["event"] == "stream_failed"
    assert entry["reason"] == "upstream_stream_error"
    assert entry["upstreamStreamError"] == {**expected, "responseId": "resp_test"}
    with open(service.workspace_root + "/.runtime/public-gateway-access.log", encoding="utf-8") as handle:
        log = handle.read()
    assert "private prompt" not in log
    assert "sk-example-key" not in log
    assert "apg_secret" not in log
