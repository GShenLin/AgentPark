"""Public callers own bounded OAuth recovery; shared Harness dispatch stays single-attempt."""
import base64
import json
import time

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from src.provider_auth import codex_oauth
from src.provider_auth.store import get_account, save_account, set_active_account, update_account_credential
from src.providers.curl_transport import CurlHttpTransport, CurlResponse
from src.cli_provider_runtime.http_transport import UpstreamHttpError
from src.public_gateway.service import PublicGatewayService
from src.public_gateway.routes import register_public_gateway_routes
from src.web_backend.public_gateway_api import PublicGatewayApiDomain


def jwt(payload):
    claims = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
    return f"header.{claims}.signature"


@pytest.fixture
def gateway(tmp_path, monkeypatch):
    monkeypatch.setattr("src.provider_auth.store.get_workspace_root", lambda: str(tmp_path))
    old = jwt({"exp": int(time.time()) + 3600, "session": "old"})
    new = jwt({"exp": int(time.time()) + 7200, "session": "new"})
    account = save_account("openai", kind="oauth", identity="test@example.com", credential={
        "auth_mode": "chatgpt", "tokens": {
            "id_token": jwt({"email": "test@example.com", "https://api.openai.com/auth": {
                "chatgpt_account_id": "chatgpt-account",
            }}),
            "access_token": old, "refresh_token": "refresh-old", "account_id": "chatgpt-account",
        },
    })
    config = {"type": "openai", "authMode": "codex", "responsesApi": True,
              "model": "upstream-model", "supportmode": ["chat"]}
    monkeypatch.setattr("src.public_gateway.store.ConfigLoader.get_provider_catalog", lambda _: {"p": config})
    monkeypatch.setattr("src.public_gateway.store.ConfigLoader.get_provider_config", lambda *_: dict(config))
    service = PublicGatewayService(str(tmp_path))
    service.replace_models({"models": [{"id": "public-model", "providerId": "p",
                                       "protocols": ["responses", "chat_completions", "messages"]}]})
    refreshes, requests = [], []

    def refresh(url, *, data):
        refreshes.append((url, data))
        return {"access_token": new, "refresh_token": "refresh-new"}

    monkeypatch.setattr(codex_oauth, "_request_json", refresh)
    return service, config, account, old, new, refreshes, requests


def upstream(monkeypatch, requests, failures, *, before_reply=None, partial=False):
    def stream(_transport, **kwargs):
        requests.append(kwargs)
        if before_reply:
            before_reply()
        if partial:
            yield json.dumps({"type": "response.created", "response": {"id": "resp_partial"}})
        status = failures[min(len(requests) - 1, len(failures) - 1)]
        if status != 200:
            yield CurlResponse(json.dumps({"error": {"code": "token_revoked"}}), status)
            return
        response = {"id": "resp_ready", "object": "response", "status": "completed",
                    "output": [{"type": "message", "role": "assistant", "content": [
                        {"type": "output_text", "text": "AgentPark gateway ready."}]}]}
        yield json.dumps({"type": "response.created", "response": {"id": "resp_ready"}})
        yield json.dumps({"type": "response.output_text.delta", "delta": "AgentPark gateway ready."})
        yield json.dumps({"type": "response.completed", "response": response})
        yield CurlResponse("", 200)

    monkeypatch.setattr(CurlHttpTransport, "stream_sse_data", stream)


@pytest.mark.parametrize("protocol", ["responses", "chat_completions"])
@pytest.mark.parametrize(("error", "status"), [
    ({"code": "server_is_overloaded"}, 503),
    ({"status_code": 503}, 503),
    ({"code": 503}, 503),
    ({"code": "rate_limit_exceeded", "status": 429}, 429),
])
def test_codex_stream_failure_reaches_nonstreaming_caller(gateway, monkeypatch, protocol, error, status):
    service, _, _, _, _, refreshes, requests = gateway

    def stream(_transport, **kwargs):
        requests.append(kwargs)
        yield json.dumps({"type": "response.created", "response": {"id": "resp_partial"}})
        yield json.dumps({"type": "response.failed", "response": {"error": {
            **error, "message": "busy", "headers": {"Retry-After": "7", "Authorization": "private"},
        }}})

    monkeypatch.setattr(CurlHttpTransport, "stream_sse_data", stream)
    with pytest.raises(UpstreamHttpError) as caught:
        service.dispatch(protocol, {"model": "public-model", "input": "hello", "stream": False,
            "messages": [{"role": "user", "content": "hello"}]})
    assert caught.value.status == status
    assert caught.value.retry_headers == {"retry-after": "7"}
    assert b"private" not in caught.value.body
    assert len(requests) == 1 and not refreshes


@pytest.mark.parametrize("protocol", ["responses", "chat_completions", "messages"])
@pytest.mark.parametrize("stream", [False, True])
def test_revoked_unexpired_token_recovers_once_on_the_same_account(gateway, monkeypatch, protocol, stream):
    service, _, account, old, new, refreshes, requests = gateway
    upstream(monkeypatch, requests, [401, 200])
    if stream:
        result = service.dispatch(protocol, {"model": "public-model", "input": "hello", "stream": True,
            "messages": [{"role": "user", "content": "hello"}], "max_tokens": 128})
        assert b"AgentPark gateway ready." in b"".join(result.stream)
    else:
        result = service.test({"model": "public-model", "protocol": protocol})
        assert result["ok"] and "AgentPark gateway ready." in json.dumps(result["response"])
    assert len(requests) == 2 and len(refreshes) == 1
    assert requests[0]["headers"]["Authorization"] == f"Bearer {old}"
    assert requests[1]["headers"]["Authorization"] == f"Bearer {new}"
    assert requests[0]["payload_json"] == requests[1]["payload_json"]
    assert all(r["headers"]["ChatGPT-Account-ID"] == "chatgpt-account" for r in requests)
    assert get_account("openai", account.id).credential["tokens"]["refresh_token"] == "refresh-new"


def test_second_401_is_not_retried_and_management_error_explains_reauthorization(gateway, monkeypatch):
    service, _, _, old, new, refreshes, requests = gateway
    upstream(monkeypatch, requests, [401])
    domain = PublicGatewayApiDomain()
    domain.service = service
    with pytest.raises(HTTPException) as caught:
        domain.test({"model": "public-model"})
    assert caught.value.status_code == 502
    assert "token_revoked" in caught.value.detail and "重新登录" in caught.value.detail
    assert old not in caught.value.detail and new not in caught.value.detail
    assert len(requests) == 2 and len(refreshes) == 1


def test_refresh_failure_stops_with_actionable_error(gateway, monkeypatch):
    service, _, _, _, _, _, requests = gateway
    upstream(monkeypatch, requests, [401])

    def revoked(*args, **kwargs):
        raise codex_oauth.CodexOAuthError("refresh token revoked")

    monkeypatch.setattr(codex_oauth, "_request_json", revoked)
    with pytest.raises(codex_oauth.CodexOAuthError, match="Reauthorize this account in Model Providers"):
        service.test({"model": "public-model"})
    assert len(requests) == 1
    domain = PublicGatewayApiDomain()
    domain.service = service
    with pytest.raises(HTTPException) as caught:
        domain.test({"model": "public-model"})
    assert caught.value.status_code == 502
    assert "重新登录对应账号" in caught.value.detail
    assert "Provider 'p'" in caught.value.detail


@pytest.mark.parametrize("status", [400, 403, 429, 503])
def test_other_http_errors_do_not_refresh_credentials(gateway, monkeypatch, status):
    service, _, _, _, _, refreshes, requests = gateway
    upstream(monkeypatch, requests, [status])
    with pytest.raises(UpstreamHttpError) as caught:
        service.test({"model": "public-model"})
    assert caught.value.status == status
    assert len(requests) == 1 and refreshes == []


@pytest.mark.parametrize("stream", [False, True])
def test_no_replay_after_upstream_output(gateway, monkeypatch, stream):
    service, _, _, _, _, refreshes, requests = gateway
    upstream(monkeypatch, requests, [401], partial=True)
    with pytest.raises(UpstreamHttpError) as caught:
        result = service.dispatch("responses", {"model": "public-model", "input": "hello", "stream": stream})
        if stream:
            b"".join(result.stream)
    assert caught.value.output_started
    assert len(requests) == 1 and refreshes == []


def test_api_key_401_does_not_attempt_oauth_recovery(gateway, monkeypatch):
    service, config, _, _, _, refreshes, requests = gateway
    config.update(authMode="api_key", apiKey="secret", baseUrl="https://example.invalid/v1")
    upstream(monkeypatch, requests, [401])
    with pytest.raises(UpstreamHttpError):
        service.dispatch("responses", {"model": "public-model", "input": "hello", "stream": True})
    assert len(requests) == 1 and refreshes == []


def test_default_account_switch_does_not_redirect_recovery(gateway, monkeypatch):
    service, _, account, _, _, refreshes, requests = gateway
    other = save_account("openai", kind="oauth", identity="other@example.com",
                         credential=account.credential, activate=False)
    upstream(monkeypatch, requests, [401, 200], before_reply=lambda: set_active_account("openai", other.id))
    assert service.test({"model": "public-model"})["ok"]
    assert get_account("openai").id == other.id
    assert get_account("openai", other.id).credential["tokens"]["refresh_token"] == "refresh-old"
    assert get_account("openai", account.id).credential["tokens"]["refresh_token"] == "refresh-new"
    assert len(requests) == 2 and len(refreshes) == 1


def test_concurrent_credential_replacement_avoids_rotating_refresh_token_twice(gateway, monkeypatch):
    service, _, account, _, new, refreshes, requests = gateway

    def replace_credentials():
        credential = get_account("openai", account.id).credential
        credential["tokens"].update(access_token=new, refresh_token="concurrently-renewed")
        update_account_credential("openai", account.id, credential)

    upstream(monkeypatch, requests, [401, 200], before_reply=replace_credentials)
    assert service.test({"model": "public-model"})["ok"]
    assert len(requests) == 2 and refreshes == []
    assert requests[1]["headers"]["Authorization"] == f"Bearer {new}"


@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize(("mode", "rejection"), [("codex", "http"), ("oauth", "sse")])
def test_lan_client_continues_history_on_new_provider_account(tmp_path, monkeypatch, stream, mode, rejection):
    monkeypatch.setattr("src.provider_auth.store.get_workspace_root", lambda: str(tmp_path))
    provider_path = tmp_path / "modelProvider.json"
    monkeypatch.setenv("AGENTPARK_CONFIG_PATH", str(provider_path))

    def select_account(owner):
        token = jwt({"exp": int(time.time()) + 3600, "sub": owner})
        account = save_account("openai", kind="oauth", identity=owner, credential={
            "auth_mode": "chatgpt", "tokens": {
                "id_token": jwt({"email": owner, "https://api.openai.com/auth": {"chatgpt_account_id": owner}}),
                "access_token": token, "refresh_token": f"refresh-{owner}", "account_id": owner,
            },
        }, activate=False)
        provider_path.write_text(json.dumps({"providers": {"ProviderA": {
            "type": "openai", "model": "gpt-test", "authMode": mode, "authAccountId": account.id,
            "responsesApi": True, "responsesReplayReasoningItems": True, "toolResultSubmissionMaxChars": 50000,
            "toolContextCompactionEnabled": False, "toolContextCompactionEveryToolCalls": 1,
            "toolContextCompactionInputTokens": 0, "toolContextCompactionCurrentInputTokens": 0,
            "toolContextCompactionOutputTokens": 0, "supportmode": ["chat"],
        }}}), encoding="utf-8")
        return account.id

    sealed = {"type": "reasoning", "id": "rs_old", "summary": [], "encrypted_content": "sealed-for-A"}
    assistant = {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "17"}]}
    requests = []

    def send(_transport, *, headers, payload_json, **_kwargs):
        body = json.loads(payload_json)
        owner = headers["ChatGPT-Account-ID"]
        requests.append((owner, body))
        if owner == "B" and sealed in body["input"]:
            error = {"code": "invalid_encrypted_content", "message": "Rejected encrypted history"}
            if rejection == "http":
                yield CurlResponse(json.dumps({"error": error}), 400)
            else:
                yield json.dumps({"type": "response.created", "response": {"id": "rejected_attempt"}})
                yield json.dumps({"type": "response.failed", "response": {"error": error}})
            return
        result = {"id": f"resp_{owner}", "status": "completed", "output": [sealed, assistant] if owner == "A" else [assistant]}
        yield json.dumps({"type": "response.completed", "response": result})
        yield CurlResponse("", 200)

    monkeypatch.setattr(CurlHttpTransport, "stream_sse_data", send)
    first_account = select_account("A")
    service = PublicGatewayService(str(tmp_path))
    service.replace_models({"models": [{"id": "gpt-test", "providerId": "ProviderA", "protocols": ["responses"]}]})
    key = service.create_key({"name": "LAN", "providerId": "ProviderA"})["created"]["key"]
    app = FastAPI()
    register_public_gateway_routes(app, service)
    with TestClient(app, client=("192.0.2.10", 42000)) as client:
        client.headers["Authorization"] = f"Bearer {key}"
        history = [{"role": "user", "content": "Remember 17"}]
        first = client.post("/v1/responses", json={"model": "gpt-test", "input": history})
        assert first.status_code == 200, first.text
        history.extend(first.json()["output"])
        history.extend([
            {"type": "function_call", "name": "lookup", "call_id": "call_1", "arguments": "{}"},
            {"type": "function_call_output", "call_id": "call_1", "output": "17"},
            {"role": "user", "content": "Which number?"},
        ])
        request = {"model": "gpt-test", "input": history, "stream": stream}
        assert client.post("/v1/responses", json=request).status_code == 200
        next_account = select_account("B")
        continued = client.post("/v1/responses", json=request)

    assert continued.status_code == 200 and "resp_B" in continued.text, continued.text
    assert "rejected_attempt" not in continued.text
    assert [owner for owner, _ in requests] == ["A", "A", "B", "B"]
    assert requests[1][1]["input"] == requests[2][1]["input"] == history
    assert requests[3][1] == {**requests[2][1], "input": [item for item in history if item != sealed]}
    billing_dir = tmp_path / ".runtime" / "public-gateway-usage"
    billed_accounts = [json.loads(line)["accountId"] for path in sorted(billing_dir.glob("*.jsonl"))
                       for line in path.read_text(encoding="utf-8").splitlines()]
    assert billed_accounts == [first_account, first_account, next_account]


@pytest.mark.parametrize(("item_kind", "error_code", "expected_attempts"), [
    ("reasoning", "invalid_encrypted_content", 2),
    ("reasoning", "invalid_request_error", 1),
    ("compaction", "invalid_encrypted_content", 1),
])
def test_history_rejection_preserves_other_errors_and_opaque_context(
    gateway, monkeypatch, item_kind, error_code, expected_attempts,
):
    service, _, _, _, _, refreshes, requests = gateway
    error_body = json.dumps({"error": {"code": error_code, "message": "original upstream failure"}})

    def reject(_transport, **kwargs):
        requests.append(json.loads(kwargs["payload_json"]))
        yield CurlResponse(error_body, 400)

    monkeypatch.setattr(CurlHttpTransport, "stream_sse_data", reject)
    payload = {"model": "public-model", "input": [
        {"type": item_kind, "encrypted_content": "protected state"},
        {"role": "user", "content": "continue"},
    ]}
    with pytest.raises(UpstreamHttpError) as caught:
        service.dispatch("responses", payload)
    assert caught.value.body.decode() == error_body
    assert len(requests) == expected_attempts and refreshes == []
    assert requests[0]["input"] == payload["input"]


def test_late_encrypted_content_stream_error_does_not_replay_output(gateway, monkeypatch):
    service, _, _, _, _, _, requests = gateway

    def late_failure(_transport, **kwargs):
        requests.append(kwargs)
        yield json.dumps({"type": "response.output_text.delta", "delta": "already delivered"})
        yield json.dumps({"type": "error", "code": "invalid_encrypted_content", "message": "upstream error"})
        yield CurlResponse("", 200)

    monkeypatch.setattr(CurlHttpTransport, "stream_sse_data", late_failure)
    result = service.dispatch("responses", {"model": "public-model", "stream": True, "input": [
        {"type": "reasoning", "encrypted_content": "protected state"}, {"role": "user", "content": "continue"},
    ]})
    frames = b"".join(result.stream)
    assert frames.count(b"already delivered") == 1 and b"invalid_encrypted_content" in frames
    assert len(requests) == 1
