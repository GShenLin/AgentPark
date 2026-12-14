import json
import urllib.parse
from types import SimpleNamespace

import pytest

from src.config_loader import ConfigLoader
from src.provider_auth import deepseek_oauth, local_cli_sync, service
from src.provider_auth.credentials import resolve_provider_request_credentials
from src.provider_auth.dsh_credentials_yaml import (
    DEEPSEEK_ACCOUNT_KEY,
    dump_dsh_credentials_yaml,
    extract_deepseek_account_grant,
    parse_dsh_credentials_yaml,
    read_dsh_credentials,
    write_dsh_credentials,
)
from src.provider_auth.local_cli_sync import (
    apply_local_cli_account,
    import_local_cli_account,
)
from src.provider_auth.native_local_accounts import read_local_account
from src.provider_auth.store import get_account, list_accounts, save_account
from src.providers.curl_transport import CurlHttpTransport


@pytest.fixture
def isolated_env(monkeypatch, tmp_path):
    workspace = tmp_path / "workspace"
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr("src.provider_auth.store.get_workspace_root", lambda: str(workspace))
    monkeypatch.setattr(local_cli_sync.Path, "home", classmethod(lambda cls: home))
    monkeypatch.setattr("src.provider_auth.native_local_accounts.Path.home", classmethod(lambda cls: home))
    monkeypatch.setattr("src.provider_auth.dsh_credentials_yaml.Path.home", classmethod(lambda cls: home))
    monkeypatch.delenv("DSH_HOME", raising=False)
    return home


def test_dsh_credentials_yaml_roundtrip_preserves_refs_and_records(tmp_path):
    path = tmp_path / ".credentials.yaml"
    doc = {
        "version": 1,
        "refs": {"DEEPSEEK_API_KEY": "sk-keep-me"},
        "records": {
            "other-plugin/default": {"kind": "grant", "payload": {"token": "other-tok"}},
            DEEPSEEK_ACCOUNT_KEY: {
                "kind": "grant",
                "payload": {"version": 1, "token": "dsh-tok-123", "issuer": "https://platform.deepseek.com"},
            },
        },
    }
    write_dsh_credentials(path, doc)
    loaded = read_dsh_credentials(path)
    assert loaded["version"] == 1
    assert loaded["refs"]["DEEPSEEK_API_KEY"] == "sk-keep-me"
    assert loaded["records"]["other-plugin/default"]["payload"]["token"] == "other-tok"
    assert extract_deepseek_account_grant(loaded) == {
        "token": "dsh-tok-123",
        "issuer": "https://platform.deepseek.com",
    }
    # Ensure roundtrip serialization stays parseable
    reparsed = parse_dsh_credentials_yaml(dump_dsh_credentials_yaml(loaded))
    assert reparsed == loaded


def test_deepseek_client_headers_set_explicit_user_agent():
    headers = deepseek_oauth._client_headers()
    ua = headers.get("User-Agent", "")
    assert ua == "AgentPark/1.0"
    assert not ua.lower().startswith("curl/")


def test_deepseek_oauth_pkce_flow_and_credentials_resolution(isolated_env, monkeypatch):
    calls: list[tuple[str, dict]] = []

    def fake_platform_request(path, *, method="POST", body=None, token=None, origin=deepseek_oauth.PLATFORM_ORIGIN, timeout=30.0):
        calls.append((path, dict(body or {})))
        if path == "/auth-api/v0/dsh/auth_init":
            return {
                "authorize_url": "https://platform.deepseek.com/dsh/authorize?req=abc",
                "authorize_id": "auth-id-1",
                "expires_in": 300,
            }
        if path == "/auth-api/v0/dsh/auth_exchange":
            return {
                "token": "dsh-live-token-xyz",
                "authorized_url": "https://platform.deepseek.com/dsh/authorized?ok=1",
                "user": {
                    "id": "u-9001",
                    "email": "alice@deepseek.test",
                    "id_profile": {"name": "Alice DS"},
                },
            }
        raise AssertionError(f"Unexpected path: {path}")

    monkeypatch.setattr(deepseek_oauth, "_platform_request", fake_platform_request)
    manager = deepseek_oauth.DeepSeekLoginManager()
    monkeypatch.setattr(deepseek_oauth, "login_manager", manager)

    started = service.start_login("deepseek")
    assert started["started"] is True
    assert started["authUrl"] == "https://platform.deepseek.com/dsh/authorize?req=abc"
    port = started["port"]
    init_path, init_body = calls[0]
    assert init_path == "/auth-api/v0/dsh/auth_init"
    assert init_body["code_challenge_method"] == "S256"
    assert init_body["redirect_uri"] == f"http://127.0.0.1:{port}/oauth/callback"

    callback_url = (
        f"http://127.0.0.1:{port}/oauth/callback?"
        + urllib.parse.urlencode({"code": "code-777", "state": init_body["state"]})
    )
    resp = CurlHttpTransport().request(url=callback_url, method="GET", follow_redirects=False, timeout_sec=10)
    assert resp.status_code == 302
    assert resp.headers.get("location") == "https://platform.deepseek.com/dsh/authorized?ok=1&login_source=web"

    status = service.provider_status("deepseek")
    assert status["authorized"] is True
    assert status["authModes"] == ["oauth", "api_key"]
    assert len(status["accounts"]) == 1
    assert status["accounts"][0]["alias"] == "Alice DS"
    assert status["accounts"][0]["identity"] == "u-9001"

    creds = resolve_provider_request_credentials({
        "type": "deepseek",
        "authMode": "oauth",
        "authProvider": "deepseek",
        "baseUrl": "https://api.deepseek.com/",
    })
    assert creds.base_url == "https://api.deepseek.com"
    assert creds.headers == {"x-dsh-auth-token": "dsh-live-token-xyz"}


def test_deepseek_local_dsh_import_apply_and_config_validation(isolated_env, monkeypatch):
    dsh_dir = isolated_env / ".dsh"
    dsh_dir.mkdir()
    cred_path = dsh_dir / ".credentials.yaml"
    write_dsh_credentials(
        cred_path,
        {
            "version": 1,
            "refs": {"DEEPSEEK_API_KEY": "sk-preserve"},
            "records": {
                DEEPSEEK_ACCOUNT_KEY: {
                    "kind": "grant",
                    "payload": {
                        "version": 1,
                        "token": "local-dsh-token-a",
                        "issuer": "https://platform.deepseek.com",
                    },
                }
            },
        },
    )
    monkeypatch.setattr(
        local_cli_sync,
        "fetch_deepseek_profile",
        lambda token, origin=deepseek_oauth.PLATFORM_ORIGIN, timeout=8.0: {
            "id": "uid-local-a",
            "name": "Local DS",
            "contact": "local@deepseek.test",
            "email": "local@deepseek.test",
        },
    )

    local_status = read_local_account("deepseek_harness")
    assert local_status["loggedIn"] is True
    assert local_status["authMode"] == "oauth"
    assert "local-dsh-token-a" not in json.dumps(local_status)

    imported = import_local_cli_account("deepseek_harness")
    assert imported["sourcePath"] == str(cred_path)
    acct_a = get_account("deepseek", imported["accountId"])
    assert acct_a is not None
    assert acct_a.credential["accessToken"] == "local-dsh-token-a"

    acct_b = save_account(
        "deepseek",
        kind="oauth",
        credential={"accessToken": "token-b", "issuer": "https://platform.deepseek.com", "identity": "uid-b"},
        identity="uid-b",
        alias="Account B",
        activate=False,
    )
    applied = apply_local_cli_account("deepseek_harness", account_id=acct_b.id)
    assert applied == {"accountId": acct_b.id, "targetPath": str(cred_path)}
    assert len(list_accounts("deepseek")) == 2

    reloaded = read_dsh_credentials(cred_path)
    assert reloaded["refs"]["DEEPSEEK_API_KEY"] == "sk-preserve"
    assert extract_deepseek_account_grant(reloaded)["token"] == "token-b"

    loader = ConfigLoader.__new__(ConfigLoader)
    validated = loader._validate_provider_config(
        "ds-oauth",
        {
            "type": "deepseek",
            "model": "deepseek-chat",
            "baseUrl": "https://api.deepseek.com",
            "authMode": "oauth",
            "authProvider": "deepseek",
            "supportmode": ["chat"],
        },
        require_api_key=True,
    )
    assert validated["authMode"] == "oauth"
    assert validated["apiKey"] == "token-b"
