from __future__ import annotations

import json
from types import SimpleNamespace

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
import pytest

from src.cli_provider_runtime.contracts import CanonicalMessage, CanonicalRequest
from src.cli_provider_runtime.gemini_adapter import GeminiGenerateContentAdapter
from src.provider_auth import google_adc
from src.provider_auth.credentials import resolve_provider_request_credentials
from src.provider_limits.provider_limit_native_chat import _probe_gemini_generate_content
from src.provider_limits.provider_limit_probe import _validate_common_config
from src.providers.curl_types import CurlHttpError, CurlResponse
from src.providers.gemini_agent import GeminiAgent


def _clear_adc_cache():
    with google_adc._CACHE_LOCK:
        google_adc._TOKEN_CACHE.clear()


def test_vertex_adc_authorized_user_cache_and_force_refresh(tmp_path, monkeypatch):
    _clear_adc_cache()
    adc_path = tmp_path / "adc.json"
    adc_path.write_text(
        json.dumps(
            {
                "type": "authorized_user",
                "client_id": "cid",
                "client_secret": "csec",
                "refresh_token": "rtok",
                "quota_project_id": "quota-proj",
            }
        ),
        encoding="utf-8",
    )
    calls = []

    def fake_request(self, *, url, method="GET", headers=None, body=None, timeout_sec=30.0, **kwargs):
        calls.append((url, method, body.decode("utf-8") if body else ""))
        idx = len(calls)
        return CurlResponse(json.dumps({"access_token": f"tok-{idx}", "expires_in": 3600}), 200)

    monkeypatch.setattr(google_adc.CurlHttpTransport, "request", fake_request)

    cfg = {
        "type": "gemini",
        "authMode": "vertex_adc",
        "googleCredentialsPath": str(adc_path),
        "vertexLocation": "global",
    }
    creds1 = resolve_provider_request_credentials(cfg)
    creds2 = resolve_provider_request_credentials(cfg)
    assert creds1.base_url == "https://aiplatform.googleapis.com/v1/projects/quota-proj/locations/global/publishers/google"
    assert creds1.headers["Authorization"] == "Bearer tok-1"
    assert creds1.headers["x-goog-user-project"] == "quota-proj"
    assert creds2.headers["Authorization"] == "Bearer tok-1"
    assert len(calls) == 1

    creds3 = resolve_provider_request_credentials(cfg, force_refresh=True)
    assert creds3.headers["Authorization"] == "Bearer tok-2"
    assert len(calls) == 2


def test_vertex_adc_service_account_jwt_exchange(tmp_path, monkeypatch):
    _clear_adc_cache()
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = private_key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode("utf-8")
    sa_path = tmp_path / "sa.json"
    sa_path.write_text(
        json.dumps(
            {
                "type": "service_account",
                "project_id": "sa-proj",
                "client_email": "bot@sa-proj.iam.gserviceaccount.com",
                "private_key": pem,
                "token_uri": "https://oauth2.googleapis.com/token",
            }
        ),
        encoding="utf-8",
    )
    captured = []

    def fake_request(self, *, url, method="GET", headers=None, body=None, timeout_sec=30.0, **kwargs):
        captured.append(body.decode("utf-8") if body else "")
        return CurlResponse(json.dumps({"access_token": "sa-tok", "expires_in": 3600}), 200)

    monkeypatch.setattr(google_adc.CurlHttpTransport, "request", fake_request)
    creds = resolve_provider_request_credentials(
        {
            "type": "gemini",
            "authMode": "vertex_adc",
            "googleCredentialsPath": str(sa_path),
            "vertexProject": "override-proj",
            "vertexLocation": "us-central1",
        }
    )
    assert creds.base_url == "https://us-central1-aiplatform.googleapis.com/v1/projects/override-proj/locations/us-central1/publishers/google"
    assert creds.headers == {"Authorization": "Bearer sa-tok", "x-goog-user-project": "override-proj"}
    assert "jwt-bearer" in captured[0]


def test_gemini_adapter_agent_and_limits_support_vertex_adc(tmp_path, monkeypatch):
    _clear_adc_cache()
    adc_path = tmp_path / "adc.json"
    adc_path.write_text(
        json.dumps(
            {
                "type": "authorized_user",
                "client_id": "cid",
                "client_secret": "csec",
                "refresh_token": "rtok",
                "quota_project_id": "vtx-proj",
            }
        ),
        encoding="utf-8",
    )
    token_seq = iter(["tok-a", "tok-b"])

    def fake_adc_http(self, *, url, **kwargs):
        return CurlResponse(json.dumps({"access_token": next(token_seq), "expires_in": 3600}), 200)

    monkeypatch.setattr(google_adc.CurlHttpTransport, "request", fake_adc_http)

    cfg = {
        "type": "gemini",
        "authMode": "vertex_adc",
        "googleCredentialsPath": str(adc_path),
        "model": "gemini-2.5-pro",
        "supportmode": ["chat"],
    }
    assert _validate_common_config(cfg, "gemini") == ""

    # 1) Limit probe sends Bearer + x-goog-user-project rather than empty x-goog-api-key.
    probed = []
    _probe_gemini_generate_content(
        cfg,
        post_json_probe=lambda url, headers, payload: probed.append((url, headers)) or SimpleNamespace(ok=True),
    )
    assert probed[0][0].startswith("https://us-central1-aiplatform.googleapis.com/")
    assert probed[0][1]["Authorization"] == "Bearer tok-a"
    assert "x-goog-api-key" not in probed[0][1]

    # 2) CLI provider adapter passes Bearer header without ?key= in URL.
    captured_req = []
    monkeypatch.setattr(
        "src.cli_provider_runtime.gemini_adapter.open_json_request",
        lambda **kw: captured_req.append(kw) or SimpleNamespace(),
    )
    monkeypatch.setattr(
        "src.cli_provider_runtime.gemini_adapter.read_json_response",
        lambda _resp: {"candidates": [{"content": {"parts": [{"text": "ok"}]}}]},
    )
    adapter = GeminiGenerateContentAdapter(cfg)
    result = adapter.complete(
        CanonicalRequest(
            model="gemini-2.5-pro",
            messages=(CanonicalMessage(role="user", content="hi"),),
            tools=(),
            stream=False,
        )
    )
    assert result.text == "ok"
    assert "?key=" not in captured_req[0]["url"]
    assert captured_req[0]["headers"]["Authorization"] == "Bearer tok-a"

    # 3) GeminiAgent refreshes token once on 401 in vertex_adc mode.
    agent = object.__new__(GeminiAgent)
    agent.provider_id = "gemini-vtx"
    agent.cancel_event = None
    agent._read_provider_config_from_file = lambda: dict(cfg)
    agent._get_messages_with_memory = lambda: [{"role": "user", "content": "hi"}]
    agent.tools = SimpleNamespace(tool_declarations=[])
    agent.Message = lambda *a, **k: None
    agent.RuntimeInstruction = lambda *a, **k: None
    agent.save_inline_images = lambda *a, **k: []
    agent._pick_candidate_content = lambda cands, run_tools: (cands[0], 0)
    agent._extract_candidate_calls_and_text = lambda parts: ([], parts[0]["text"], True)

    seen_auth = []

    def fake_agent_post(self, *, url, body=None, headers=None, method="GET", timeout_sec=60.0, **kwargs):
        if "oauth2.googleapis.com" in url:
            return CurlResponse(json.dumps({"access_token": next(token_seq), "expires_in": 3600}), 200)
        seen_auth.append((headers or {}).get("Authorization"))
        if len(seen_auth) == 1:
            return CurlResponse('{"error":"expired"}', 401)
        return CurlResponse(json.dumps({"candidates": [{"content": {"parts": [{"text": "refreshed ok"}]}}]}), 200)

    monkeypatch.setattr("src.providers.gemini_agent.CurlHttpTransport.request", fake_agent_post)
    monkeypatch.setattr("src.providers.gemini_agent.acquire_provider_pressure", lambda _self: _DummyCtx())
    assert GeminiAgent.Send(agent) == "refreshed ok"
    assert seen_auth == ["Bearer tok-a", "Bearer tok-b"]


class _DummyCtx:
    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False
