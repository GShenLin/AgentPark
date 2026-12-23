import json
from pathlib import Path

from src.config_loader import ConfigLoader
from src.provider_auth.credentials import resolve_provider_request_credentials
from src.provider_auth.service import (
    add_api_key_account,
    add_custom_endpoint,
    delete_custom_endpoint,
    provider_status,
    update_custom_endpoint,
)
from src.provider_auth.store import (
    get_account,
    list_accounts,
    list_custom_endpoints,
    remove_account,
    save_account,
    save_custom_endpoint,
    set_active_account,
)


def _isolate(monkeypatch, tmp_path):
    monkeypatch.setattr("src.provider_auth.store.get_workspace_root", lambda: str(tmp_path))


def test_provider_accounts_are_separated_and_switchable(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    first = save_account("kimi", kind="oauth", credential={"accessToken": "first"}, identity="first@example.com")
    second = save_account("kimi", kind="oauth", credential={"accessToken": "second"}, identity="second@example.com")

    assert get_account("kimi").id == second.id
    assert set_active_account("kimi", first.id) is True
    assert get_account("kimi").credential["accessToken"] == "first"
    assert len(list_accounts("kimi")) == 2
    assert (tmp_path / ".auth" / "kimi" / "accounts" / f"{first.id}.json").is_file()


def test_removing_active_account_promotes_remaining_account(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    first = save_account("deepseek", kind="api_key", credential={"apiKey": "one"}, identity="one")
    second = save_account("deepseek", kind="api_key", credential={"apiKey": "two"}, identity="two")

    assert remove_account("deepseek", second.id) is True
    assert get_account("deepseek").id == first.id


def test_api_key_accounts_drive_runtime_credentials(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    add_api_key_account("deepseek", api_key="secret-one", identity="team-one")
    add_api_key_account("deepseek", api_key="secret-two", identity="team-two")
    first_id = next(item["id"] for item in list_accounts("deepseek") if item["identity"] == "team-one")

    assert set_active_account("deepseek", first_id)
    credentials = resolve_provider_request_credentials(
        {"authMode": "api_key", "authProvider": "deepseek", "baseUrl": "https://api.deepseek.com"}
    )
    assert credentials.headers == {"Authorization": "Bearer secret-one"}


def test_account_indexes_never_contain_secrets(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    save_account("xai", kind="api_key", credential={"apiKey": "super-secret"}, identity="work")

    index = json.loads((tmp_path / ".auth" / "xai" / "accounts.json").read_text(encoding="utf-8"))
    assert "super-secret" not in json.dumps(index)


def test_config_loader_resolves_provider_pinned_api_key_account(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    first = save_account("deepseek", kind="api_key", credential={"apiKey": "first-key"}, identity="first")
    second = save_account("deepseek", kind="api_key", credential={"apiKey": "second-key"}, identity="second")
    config_path = Path(tmp_path, "modelProvider.json")
    config_path.write_text(json.dumps({
        "providers": {
            "pinned": {
                "type": "deepseek",
                "model": "deepseek-chat",
                "baseUrl": "https://api.deepseek.com",
                "authMode": "api_key",
                "authProvider": "deepseek",
                "authAccountId": first.id,
                "supportmode": ["chat"],
            }
        }
    }), encoding="utf-8")
    monkeypatch.setenv("AGENTPARK_CONFIG_PATH", str(config_path))

    provider = ConfigLoader().get_provider_config("pinned")

    assert provider["apiKey"] == "first-key"
    assert provider["authAccountId"] == first.id
    assert provider["resolvedAuthAccountId"] == first.id
    assert get_account("deepseek").id == second.id


def test_custom_endpoints_support_multiple_keys_without_colliding_with_official_keys(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    official_oauth = save_account("openai", kind="oauth", credential={"tokens": {}}, identity="shared-name")
    official_key = save_account("openai", kind="api_key", credential={"apiKey": "official-secret"}, identity="shared-name", activate=False)
    ep1 = save_custom_endpoint("openai", base_url="https://openrouter.ai/api/v1/", label="OpenRouter")
    ep2 = save_custom_endpoint("openai", base_url="https://relay.example.com/v1", label="Relay")

    assert ep1["baseUrl"] == "https://openrouter.ai/api/v1"
    ep1_key1 = save_account("openai", kind="api_key", credential={"apiKey": "or-secret-1"}, identity="shared-name", endpoint_id=ep1["id"], activate=False)
    ep1_key2 = save_account("openai", kind="api_key", credential={"apiKey": "or-secret-2"}, identity="backup", endpoint_id=ep1["id"], activate=False)
    ep2_key1 = save_account("openai", kind="api_key", credential={"apiKey": "relay-secret"}, identity="shared-name", endpoint_id=ep2["id"], activate=False)

    ids = {official_oauth.id, official_key.id, ep1_key1.id, ep1_key2.id, ep2_key1.id}
    assert len(ids) == 5
    assert ep1_key1.endpoint_id == ep1["id"]
    assert ep1_key1.base_url == "https://openrouter.ai/api/v1"
    assert get_account("openai", official_oauth.id).kind == "oauth"
    assert get_account("openai", official_key.id).credential["apiKey"] == "official-secret"
    assert get_account("openai", ep1_key1.id).credential["apiKey"] == "or-secret-1"

    index_text = (tmp_path / ".auth" / "openai" / "accounts.json").read_text(encoding="utf-8")
    for secret in ("official-secret", "or-secret-1", "or-secret-2", "relay-secret"):
        assert secret not in index_text

    updated = update_custom_endpoint("openai", ep1["id"], base_url="https://openrouter.ai/api/v2/", label="OpenRouter v2")
    assert any(item["baseUrl"] == "https://openrouter.ai/api/v2" and item["label"] == "OpenRouter v2" for item in updated["customEndpoints"])
    assert get_account("openai", ep1_key1.id).base_url == "https://openrouter.ai/api/v2"
    assert get_account("openai", ep1_key2.id).base_url == "https://openrouter.ai/api/v2"

    after_delete = delete_custom_endpoint("openai", ep1["id"])
    assert [item["id"] for item in list_custom_endpoints("openai")] == [ep2["id"]]
    assert get_account("openai", ep1_key1.id) is None
    assert get_account("openai", ep1_key2.id) is None
    assert not (tmp_path / ".auth" / "openai" / "accounts" / f"{ep1_key1.id}.json").exists()
    assert get_account("openai", ep2_key1.id) is not None
    assert len(after_delete["customEndpoints"]) == 1


def test_custom_endpoint_key_resolves_runtime_credentials_and_config_loader(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    status = add_custom_endpoint("anthropic", base_url="https://relay.anthropic.test/v1", label="Anthropic Relay")
    endpoint_id = status["customEndpoints"][0]["id"]
    status = add_api_key_account(
        "anthropic",
        api_key="claude-relay-secret",
        alias="Relay Key",
        endpoint_id=endpoint_id,
        activate=False,
    )
    relay_account = next(item for item in status["accounts"] if item["endpointId"] == endpoint_id)

    creds = resolve_provider_request_credentials({
        "type": "claude",
        "authMode": "api_key",
        "authAccountId": relay_account["id"],
    })
    assert creds.base_url == "https://relay.anthropic.test/v1"
    assert creds.headers["x-api-key"] == "claude-relay-secret"

    config_path = Path(tmp_path, "modelProvider.json")
    config_path.write_text(json.dumps({
        "providers": {
            "claude_relay": {
                "type": "claude",
                "model": "claude-sonnet-4-6",
                "authMode": "api_key",
                "authProvider": "anthropic",
                "authAccountId": relay_account["id"],
                "supportmode": ["chat"],
            }
        }
    }), encoding="utf-8")
    monkeypatch.setenv("AGENTPARK_CONFIG_PATH", str(config_path))

    loaded = ConfigLoader().get_provider_config("claude_relay")
    assert loaded["apiKey"] == "claude-relay-secret"
    assert loaded["baseUrl"] == "https://relay.anthropic.test/v1"
    assert provider_status("anthropic")["customEndpoints"][0]["id"] == endpoint_id


def test_openai_pool_activation_is_mutually_exclusive_between_oauth_and_custom_api_key(monkeypatch, tmp_path):
    import base64
    import time

    _isolate(monkeypatch, tmp_path)

    def make_jwt(payload):
        encoded = base64.urlsafe_b64encode(json.dumps(payload).encode("utf-8")).decode("ascii").rstrip("=")
        return f"header.{encoded}.sig"

    oauth_cred = {
        "auth_mode": "chatgpt",
        "OPENAI_API_KEY": None,
        "tokens": {
            "id_token": make_jwt({
                "email": "owner@example.test",
                "https://api.openai.com/auth": {
                    "chatgpt_account_id": "acct-123456",
                    "chatgpt_plan_type": "pro",
                },
            }),
            "access_token": make_jwt({"exp": int(time.time()) + 3600}),
            "refresh_token": "refresh-tok",
            "account_id": "acct-123456",
        },
        "last_refresh": "2026-01-01T00:00:00Z",
    }
    oauth_acc = save_account("openai", kind="oauth", credential=oauth_cred, identity="owner@example.test", activate=True)
    ep = save_custom_endpoint("openai", base_url="https://openrouter.ai/api/v1", label="OpenRouter")
    custom_key = save_account("openai", kind="api_key", credential={"apiKey": "sk-or-1"}, identity="OR Key", endpoint_id=ep["id"], activate=False)

    status_oauth = provider_status("openai")
    assert status_oauth["activeAccountId"] == oauth_acc.id
    assert [a["id"] for a in status_oauth["accounts"] if a["active"]] == [oauth_acc.id]
    assert len(status_oauth["customEndpoints"]) == 1

    assert set_active_account("openai", custom_key.id) is True
    status_custom = provider_status("openai")
    assert status_custom["activeAccountId"] == custom_key.id
    assert [a["id"] for a in status_custom["accounts"] if a["active"]] == [custom_key.id]

    assert set_active_account("openai", oauth_acc.id) is True
    status_back = provider_status("openai")
    assert status_back["activeAccountId"] == oauth_acc.id
    assert [a["id"] for a in status_back["accounts"] if a["active"]] == [oauth_acc.id]
