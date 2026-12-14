"""Exercise real gateway adapters, substituting only the upstream HTTP boundary."""
import io
import json
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.cli_provider_runtime.http_transport import UpstreamResponse
from src.provider_auth.credentials import ProviderRequestCredentials
from src.providers import provider_pressure
from src.providers.curl_transport import CurlHttpTransport, CurlResponse
from src.public_gateway.routes import register_public_gateway_routes
from src.public_gateway.service import PublicGatewayService


@pytest.mark.parametrize("native_responses", [False, True])
@pytest.mark.parametrize("stream", [False, True])
def test_same_provider_sends_each_model_id_in_upstream_http_body(tmp_path, monkeypatch, native_responses, stream):
    config = {
        "type": "openai", "model": "default-must-not-be-used", "responsesApi": native_responses,
        "supportmode": ["chat"], "authMode": "api_key", "baseUrl": "https://example.invalid/v1",
    }
    monkeypatch.setattr("src.public_gateway.store.ConfigLoader.get_provider_config", lambda *_: dict(config))
    monkeypatch.setattr("src.public_gateway.store.ConfigLoader.get_provider_catalog", lambda *_: {"shared": config})
    calls = []

    def credentials(*_args, **_kwargs):
        return ProviderRequestCredentials("https://example.invalid/v1", {"Authorization": "Bearer fixture-key"})

    def upstream(**kwargs):
        calls.append(kwargs)
        model_id = kwargs["payload"]["model"]
        if native_responses:
            response = {"id": "resp_test", "object": "response", "model": model_id,
                        "output_text": "ready", "output": [], "status": "completed"}
            frames = [
                {"type": "response.created", "response": {"id": "resp_test", "model": model_id}},
                {"type": "response.output_text.delta", "delta": "ready"},
                {"type": "response.completed", "response": response},
            ]
            sse = "".join(f"event: {frame['type']}\ndata: {json.dumps(frame)}\n\n" for frame in frames)
        else:
            response = {"id": "chat_test", "model": model_id, "choices": [
                {"index": 0, "message": {"role": "assistant", "content": "ready"}, "finish_reason": "stop"},
            ]}
            frames = [
                {"id": "chat_test", "choices": [{"index": 0, "delta": {"content": "ready"}}]},
                {"id": "chat_test", "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
            ]
            sse = "".join(f"data: {json.dumps(frame)}\n\n" for frame in frames) + "data: [DONE]\n\n"
        content_type = "text/event-stream" if kwargs["stream"] else "application/json"
        body = sse if kwargs["stream"] else json.dumps(response)
        return UpstreamResponse(200, {"content-type": content_type}, io.BytesIO(body.encode()))

    module = "gateway_dispatch" if native_responses else "openai_chat_adapter"
    monkeypatch.setattr(f"src.cli_provider_runtime.{module}.resolve_provider_request_credentials", credentials)
    monkeypatch.setattr(f"src.cli_provider_runtime.{module}.open_json_request", upstream)
    service = PublicGatewayService(str(tmp_path))
    model_ids = ["model-a", "model-b", "model-c"]
    service.replace_models({"models": [
        {"id": model_id, "providerId": "shared", "protocols": ["responses", "chat_completions", "messages"]}
        for model_id in model_ids
    ]})
    key = service.create_key({"name": "transport-test"})["created"]["key"]
    app = FastAPI()
    register_public_gateway_routes(app, service)
    client = TestClient(app)
    client.headers["Authorization"] = f"Bearer {key}"
    endpoints = ["responses"] if native_responses else ["responses", "chat/completions", "messages"]
    for model_id in model_ids:
        for endpoint in endpoints:
            payload = {"model": model_id, "stream": stream}
            if endpoint == "responses":
                payload["input"] = "ready?"
            else:
                payload.update(messages=[{"role": "user", "content": "ready?"}], max_tokens=32)
            result = client.post(f"/v1/{endpoint}", json=payload)
            assert result.status_code == 200, result.text
            assert "ready" in result.text
            assert calls[-1]["payload"]["model"] == model_id
            expected_path = "responses" if native_responses else "chat/completions"
            assert calls[-1]["url"] == f"https://example.invalid/v1/{expected_path}"
            assert calls[-1]["headers"]["Authorization"] == "Bearer fixture-key"
    assert len(calls) == len(model_ids) * len(endpoints)
    assert config["model"] == "default-must-not-be-used"


@pytest.mark.parametrize("stream", [False, True])
def test_gateway_shares_provider_limit_and_records_usage(tmp_path, monkeypatch, stream):
    config = {
        "type": "openai", "model": "default", "responsesApi": True, "supportmode": ["chat"],
        "authMode": "api_key", "apiKey": "test-key", "baseUrl": "https://example.invalid/v1",
        "concurrencyLimit": 1, "tpmLimit": 100, "toolResultSubmissionMaxChars": 10000,
        "responsesReplayReasoningItems": False,
    }
    providers = {"shared": config, "other": {key: value for key, value in config.items() if key != "tpmLimit"}}
    config_path = tmp_path / "modelProvider.json"
    config_path.write_text(json.dumps({"providers": providers}), encoding="utf-8")
    monkeypatch.setenv("AGENTPARK_CONFIG_PATH", str(config_path))
    manager = provider_pressure.ProviderPressureManager()
    monkeypatch.setattr(provider_pressure, "_MANAGER", manager)

    def snapshot():
        return {row["provider_id"]: row for row in manager.snapshot()["providers"]}

    def response(payload_json):
        return {
            "id": "resp_test", "object": "response", "model": json.loads(payload_json)["model"],
            "status": "completed", "output": [],
            "usage": {"input_tokens": 7, "output_tokens": 3, "total_tokens": 10},
        }

    def post(transport, *, payload_json, **kwargs):
        with transport._provider_pressure_slot():
            assert snapshot()[transport.provider_id]["in_flight"] == 1
            return CurlResponse(json.dumps(response(payload_json)), 200)

    def sse(transport, *, payload_json, **kwargs):
        with transport._provider_pressure_slot():
            assert snapshot()[transport.provider_id]["in_flight"] == 1
            yield json.dumps({"type": "response.completed", "response": response(payload_json)})
            yield CurlResponse("", 200)

    monkeypatch.setattr(CurlHttpTransport, "post_json_response", post)
    monkeypatch.setattr(CurlHttpTransport, "stream_sse_data", sse)
    service = PublicGatewayService(str(tmp_path))
    service.replace_models({"models": [
        {"id": model, "providerId": provider, "protocols": ["responses"]}
        for model, provider in (("model-a", "shared"), ("model-b", "shared"), ("model-c", "other"))
    ]})
    key = service.create_key({"name": "pressure-test"})["created"]["key"]
    app = FastAPI()
    register_public_gateway_routes(app, service)

    with TestClient(app) as client, ThreadPoolExecutor(max_workers=2) as pool:
        def send(model):
            return client.post(
                "/v1/responses", headers={"Authorization": f"Bearer {key}"},
                json={"model": model, "input": "ready?", "stream": stream},
            )

        with manager.acquire("shared"):
            first = pool.submit(send, "model-a")
            second = pool.submit(send, "model-b")
            deadline = time.monotonic() + 3
            while snapshot()["shared"]["queued"] < 2 and time.monotonic() < deadline:
                time.sleep(0.01)
            assert snapshot()["shared"]["queued"] == 2, [
                future.result().text for future in (first, second) if future.done()
            ]
            assert send("model-c").status_code == 200
        assert first.result(timeout=3).status_code == 200
        assert second.result(timeout=3).status_code == 200

    rows = snapshot()
    assert set(rows) == {"shared", "other"}
    assert rows["shared"]["in_flight"] == rows["shared"]["queued"] == 0
    assert rows["shared"]["peak_in_flight"] == 1
    assert rows["shared"]["peak_queued"] == 2
    assert rows["shared"]["rpm_used"] == rows["shared"]["peak_rpm_used"] == 3
    assert rows["shared"]["input_tpm_used"] == 14
    assert rows["shared"]["output_tpm_used"] == 6
    assert rows["other"]["tpm_used"] == 10
    assert rows["other"]["tpm_limit"] is None
    assert rows["other"]["rpm_used"] == rows["other"]["peak_rpm_used"] == 1

    if stream:
        result = service.dispatch("responses", {"model": "model-a", "input": "ready?", "stream": True})
        assert snapshot()["shared"]["in_flight"] == 1
        result.stream.close()
        assert snapshot()["shared"]["in_flight"] == 0
