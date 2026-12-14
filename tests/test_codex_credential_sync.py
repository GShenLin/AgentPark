import base64
import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.provider_auth import codex_oauth, codex_quota
from src.providers.curl_types import CurlResponse
from src.provider_auth.codex_credential_sync import (
    apply_local_codex_account,
    import_local_codex_account,
    sync_local_codex_credentials,
)
from src.provider_auth.codex_oauth import CodexOAuthError
from src.provider_auth.store import get_account, list_accounts, save_account
from src.web_backend.provider_auth_api import ProviderAuthApiDomain
from src.web_backend.route_registry import ApiRouteRegistry


def jwt(claims):
    encoded = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return f"header.{encoded}.signature"


def auth(email="user@example.com", account_id="account-one", refresh="local-secret"):
    return {
        "auth_mode": "chatgpt",
        "tokens": {
            "id_token": jwt({"email": email, "https://api.openai.com/auth": {"chatgpt_account_id": account_id}}),
            "access_token": jwt({"exp": int(time.time()) + 3600}),
            "refresh_token": refresh,
            "account_id": account_id,
        },
        "last_refresh": "2026-09-28T00:00:00Z",
    }


@pytest.fixture
def local_store(monkeypatch, tmp_path):
    workspace = tmp_path / "workspace"
    monkeypatch.setattr("src.provider_auth.store.get_workspace_root", lambda: str(workspace))
    codex_home = tmp_path / "custom codex home"
    codex_home.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    monkeypatch.setattr(codex_oauth.CurlHttpTransport, "request", lambda *a, **kw: pytest.fail("unexpected HTTP request"))
    path = codex_home / "auth.json"
    path.write_text(json.dumps(auth()), encoding="utf-8")
    return path


def test_sync_replaces_stale_credentials_without_modifying_codex(local_store):
    old = save_account("openai", kind="oauth", credential=auth(refresh="already-used"), identity="user@example.com", alias="Work")
    before = local_store.read_bytes()
    result = sync_local_codex_credentials(account_id=old.id)
    updated = get_account("openai", old.id)
    assert updated.credential["tokens"]["refresh_token"] == "local-secret"
    assert updated.alias == "Work"
    assert result == {"accountId": old.id, "sourcePath": str(local_store)}
    assert local_store.read_bytes() == before
    assert len(list_accounts("openai")) == 1


def test_sync_first_account_uses_custom_codex_home(local_store):
    result = sync_local_codex_credentials()
    assert get_account("openai").id == result["accountId"]
    assert get_account("openai").credential == json.loads(local_store.read_text(encoding="utf-8"))
    assert "local-secret" not in json.dumps(result)


def test_sync_defaults_to_backend_users_home(monkeypatch, local_store):
    monkeypatch.delenv("CODEX_HOME")
    home = local_store.parent / "backend-user"
    (home / ".codex").mkdir(parents=True)
    source = home / ".codex" / "auth.json"
    source.write_bytes(local_store.read_bytes())
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    assert sync_local_codex_credentials()["sourcePath"] == str(source)


def test_sync_pinned_account_does_not_switch_global_active_account(local_store):
    target = save_account("openai", kind="oauth", credential=auth(refresh="old"), identity="user@example.com")
    other = save_account("openai", kind="oauth", credential=auth("other@example.com", "other"), identity="other@example.com")
    sync_local_codex_credentials(account_id=target.id)
    assert get_account("openai").id == other.id
    assert get_account("openai", target.id).credential["tokens"]["refresh_token"] == "local-secret"


def test_import_keeps_other_workspace_and_reuses_the_matching_account(local_store):
    existing = auth("user@example.com", "other-workspace", "original-secret")
    other = save_account("openai", kind="oauth", credential=existing, identity="user@example.com")
    source = local_store.read_bytes()
    imported = import_local_codex_account()
    assert imported["accountId"] != other.id
    assert import_local_codex_account() == imported
    assert get_account("openai").id == other.id
    assert get_account("openai", other.id).credential == existing
    assert len(list_accounts("openai")) == 2
    assert local_store.read_bytes() == source


@pytest.mark.parametrize("email,account_id", [("other@example.com", "account-one"), ("user@example.com", "other-workspace")])
def test_mismatch_does_not_overwrite_or_add_an_account(local_store, email, account_id):
    old_payload = auth(email, account_id, "original-secret")
    old = save_account("openai", kind="oauth", credential=old_payload, identity=email)
    with pytest.raises(CodexOAuthError, match="不一致"):
        sync_local_codex_credentials(account_id=old.id)
    assert get_account("openai", old.id).credential == old_payload
    assert len(list_accounts("openai")) == 1


def test_workspace_id_alone_is_not_enough_to_match_users(local_store):
    payload = auth(email="")
    save_account("openai", kind="oauth", credential=payload, identity="account-one")
    local_store.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(CodexOAuthError, match="不一致"):
        sync_local_codex_credentials()


@pytest.mark.parametrize("mutation", [
    lambda d: d.update(auth_mode="apikey"),
    lambda d: d["tokens"].update(refresh_token={"secret": "not-a-string"}),
    lambda d: d["tokens"].update(access_token=jwt({"exp": int(time.time()) - 60})),
    lambda d: d["tokens"].update(access_token=jwt({"exp": "not-an-integer"})),
    lambda d: d["tokens"].update(account_id="wrong-account"),
    lambda d: d["tokens"].update(
        id_token=jwt({"sub": "member-a", "email": "user@example.com"}),
        access_token=jwt({"sub": "member-b", "exp": int(time.time()) + 3600}),
    ),
    lambda d: d["tokens"].update(access_token=jwt({"exp": int(time.time()) + 3600, "https://api.openai.com/auth": {"chatgpt_account_id": "wrong"}})),
])
def test_invalid_source_preserves_existing_credentials(local_store, mutation):
    old_payload = auth(refresh="original-secret")
    old = save_account("openai", kind="oauth", credential=old_payload, identity="user@example.com")
    payload = auth()
    mutation(payload)
    local_store.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(CodexOAuthError):
        sync_local_codex_credentials(account_id=old.id)
    assert get_account("openai", old.id).credential == old_payload


@pytest.mark.parametrize("mode", ["keyring", "auto", "ephemeral"])
def test_non_file_store_is_explicitly_rejected_even_with_stale_file(local_store, mode):
    (local_store.parent / "config.toml").write_text(f'cli_auth_credentials_store = "{mode}"', encoding="utf-8")
    with pytest.raises(CodexOAuthError, match="仅支持"):
        sync_local_codex_credentials()
    assert list_accounts("openai") == []


def test_missing_file_explains_which_device_is_read(local_store):
    local_store.unlink()
    with pytest.raises(CodexOAuthError, match="运行 AgentPark 服务的设备"):
        sync_local_codex_credentials()


def test_invalid_json_does_not_echo_secret(local_store):
    local_store.write_text('SECRET-INVALID-JSON', encoding="utf-8")
    with pytest.raises(CodexOAuthError) as caught:
        sync_local_codex_credentials()
    assert "SECRET-INVALID-JSON" not in str(caught.value)


def test_unknown_target_is_not_silently_created(local_store):
    with pytest.raises(CodexOAuthError, match="已不存在"):
        sync_local_codex_credentials(account_id="a" * 12)
    assert list_accounts("openai") == []


def test_sync_api_contract_and_secret_free_response(local_store):
    domain = ProviderAuthApiDomain(SimpleNamespace())
    app = FastAPI()
    method, path, resolver = next(route for route in ApiRouteRegistry.ROUTES if route[1].endswith("/codex/sync-local"))
    getattr(app, method)(path)(resolver(SimpleNamespace(provider_auth_api=domain)))
    with TestClient(app) as client:
        response = client.post(path, json={"accountId": None})
        assert response.status_code == 200
        result = response.json()
        assert result["status"]["authorized"] is True
        assert result["status"]["activeAccountId"] == result["accountId"]
        assert "local-secret" not in response.text
        assert "access_token" not in response.text
        assert client.post(path, json={"accountId": 123}).status_code == 422
        assert client.post(path, json={"sourcePath": "/arbitrary/file"}).status_code == 422
        local_store.unlink()
        failure = client.post(path, json={})
        assert failure.status_code == 409
        assert "未找到" in failure.json()["detail"]


@pytest.mark.parametrize("status,body,first_401", [
    (401, {"error": {"code": "refresh_token_reused"}}, False),
    (400, {"error": "invalid_grant"}, True),
])
def test_quota_recovers_same_account_and_reuses_it(local_store, monkeypatch, status, body, first_401):
    old = auth(refresh="used")
    old["tokens"]["access_token"] = jwt({"exp": int(time.time()) + (7200 if first_401 else -60)})
    target = save_account("openai", kind="oauth", credential=old, identity="user@example.com", alias="Work")
    other = save_account("openai", kind="oauth", credential=auth("other@example.com", "other"), identity="other")
    original = local_store.read_bytes()
    candidate = json.loads(original)
    requests = []

    def request(_self, *, url, **kwargs):
        if url.endswith("/oauth/token"):
            requests.append("refresh")
            assert json.loads(kwargs["body"])["refresh_token"] == "used"
            return CurlResponse(json.dumps(body), status)
        assert url.endswith("/wham/usage")
        if kwargs["headers"]["Authorization"] == "Bearer " + old["tokens"]["access_token"]:
            requests.append("rejected quota")
            return CurlResponse("", 401)
        assert kwargs["headers"]["Authorization"] == "Bearer " + candidate["tokens"]["access_token"]
        requests.append("quota")
        return CurlResponse('{"rate_limit": {}}', 200)

    monkeypatch.setattr(codex_oauth.CurlHttpTransport, "request", request)
    for _ in range(2):
        assert codex_quota.read_codex_quota(target.id)["windows"] == []
    assert requests == (["rejected quota"] if first_401 else []) + ["refresh", "quota", "quota"]
    assert get_account("openai", target.id).credential == candidate
    assert get_account("openai", target.id).alias == "Work"
    assert get_account("openai").id == other.id
    assert local_store.read_bytes() == original


@pytest.mark.parametrize("case,message", [
    ("other-user", "其他账号"), ("other-workspace", "其他账号"), ("missing", "未找到"),
    ("expired", "已过期"), ("rejected-token", "没有可替换"),
])
def test_failed_local_recovery_preserves_bound_account(local_store, monkeypatch, case, message):
    old = auth(refresh="used")
    target = save_account("openai", kind="oauth", credential=old, identity="user@example.com")
    candidates = {"other-user": auth("other@example.com"), "other-workspace": auth(account_id="other")}
    local = candidates.get(case, auth())
    if case == "expired":
        local["tokens"]["access_token"] = jwt({"exp": int(time.time()) - 1})
    if case == "rejected-token":
        local["tokens"]["access_token"] = old["tokens"]["access_token"]
    if case == "missing":
        local_store.unlink()
    else:
        local_store.write_text(json.dumps(local), encoding="utf-8")
    monkeypatch.setattr(codex_oauth.CurlHttpTransport, "request", lambda *a, **kw: CurlResponse("", 401))
    with pytest.raises(codex_oauth.CodexRecoveryError, match=message):
        codex_oauth.refresh_authorization(account_id=target.id, rejected_access_token=old["tokens"]["access_token"])
    assert get_account("openai", target.id).credential == old


@pytest.mark.parametrize("status", [400, 429, 503])
def test_unrelated_refresh_errors_preserve_account(local_store, monkeypatch, status):
    old = auth(refresh="used")
    old["tokens"]["access_token"] = jwt({"exp": int(time.time()) - 1})
    target = save_account("openai", kind="oauth", credential=old, identity="user@example.com")
    monkeypatch.setattr(codex_oauth.CurlHttpTransport, "request", lambda *a, **kw: CurlResponse('{"error":"server_error"}', status))
    with pytest.raises(CodexOAuthError, match=f"HTTP {status}"):
        codex_oauth.refresh_authorization(account_id=target.id)
    assert get_account("openai", target.id).credential == old


def test_apply_writes_selected_account_to_local_codex_and_preserves_rotated_previous_token(local_store):
    first = save_account(
        "openai",
        kind="oauth",
        credential=auth("user@example.com", "account-one", refresh="older-stored-refresh"),
        identity="user@example.com",
    )
    second = save_account(
        "openai",
        kind="oauth",
        credential=auth("second@example.com", "account-two", refresh="second-secret"),
        identity="second@example.com",
        activate=False,
    )
    # Local auth.json currently holds rotated tokens for `first` (refresh="local-secret").
    result = apply_local_codex_account(account_id=second.id)
    assert result == {"accountId": second.id, "targetPath": str(local_store)}
    assert get_account("openai").id == second.id
    # Rotated token for `first` was preserved in AgentPark before replacing auth.json.
    assert get_account("openai", first.id).credential["tokens"]["refresh_token"] == "local-secret"
    written = json.loads(local_store.read_text(encoding="utf-8"))
    assert written["auth_mode"] == "chatgpt"
    assert written["OPENAI_API_KEY"] is None
    assert written["tokens"]["account_id"] == "account-two"
    assert written["tokens"]["refresh_token"] == "second-secret"


def test_apply_creates_missing_local_auth_json_and_rejects_non_file_or_non_oauth(local_store):
    local_store.unlink()
    account = save_account(
        "openai",
        kind="oauth",
        credential=auth("solo@example.com", "acct-solo", refresh="solo-secret"),
        identity="solo@example.com",
    )
    result = apply_local_codex_account(account_id=account.id)
    assert result["accountId"] == account.id
    assert local_store.is_file()
    assert json.loads(local_store.read_text(encoding="utf-8"))["tokens"]["account_id"] == "acct-solo"

    api_key_account = save_account("openai", kind="api_key", credential={"apiKey": "sk-test"}, identity="key-1", activate=False)
    with pytest.raises(CodexOAuthError, match="OAuth"):
        apply_local_codex_account(account_id=api_key_account.id)

    (local_store.parent / "config.toml").write_text('cli_auth_credentials_store = "keyring"', encoding="utf-8")
    with pytest.raises(CodexOAuthError, match="仅支持"):
        apply_local_codex_account(account_id=account.id)


def test_apply_api_requires_local_desktop_and_returns_secret_free_status(local_store, monkeypatch):
    local_store.unlink()
    account = save_account(
        "openai",
        kind="oauth",
        credential=auth("desktop@example.com", "acct-desktop", refresh="desktop-secret"),
        identity="desktop@example.com",
    )
    domain = ProviderAuthApiDomain(SimpleNamespace())
    app = FastAPI()
    method, path, resolver = next(route for route in ApiRouteRegistry.ROUTES if route[1].endswith("/local-accounts/{target_id}/apply"))
    getattr(app, method)(path)(resolver(SimpleNamespace(provider_auth_api=domain)))
    codex_path = path.replace("{target_id}", "codex")

    with TestClient(app) as client:
        monkeypatch.setattr("src.web_backend.provider_auth_api.is_local_desktop_request", lambda _req: False)
        assert client.post(codex_path, json={"accountId": account.id}).status_code == 403
        assert not local_store.exists()

        monkeypatch.setattr("src.web_backend.provider_auth_api.is_local_desktop_request", lambda _req: True)
        response = client.post(codex_path, json={"accountId": account.id})
        assert response.status_code == 200
        body = response.json()
        assert body["accountId"] == account.id
        assert body["status"]["activeAccountId"] == account.id
        assert body["localAccount"]["loggedIn"] is True
        assert body["localAccount"]["account"] == "desktop@example.com"
        assert "desktop-secret" not in response.text
        assert "access_token" not in response.text
        assert client.post(codex_path, json={"accountId": "not-hex"}).status_code == 422
        assert client.post(codex_path, json={"targetPath": "/etc/passwd"}).status_code == 422
