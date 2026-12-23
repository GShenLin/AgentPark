import base64
import json
import time

from fastapi.testclient import TestClient

import src.web_backend as backend
from src.config_loader import ConfigLoader
from src.provider_auth.store import save_account, save_custom_endpoint, set_active_account
from src.provider_models import resolve_provider_model
from src.provider_options import build_provider_support_list
from src.provider_selection_schema import provider_selection_schema


def _jwt(payload: dict) -> str:
    encoded = base64.urlsafe_b64encode(json.dumps(payload).encode("utf-8")).decode("ascii").rstrip("=")
    return f"header.{encoded}.signature"


def test_official_providers_appear_in_catalog_api_and_follow_active_account(monkeypatch, tmp_path):
    monkeypatch.setattr("src.config_loader.get_workspace_root", lambda: str(tmp_path))
    monkeypatch.setattr("src.provider_auth.store.get_workspace_root", lambda: str(tmp_path))
    monkeypatch.setattr("src.config_loader.api_key_store_path", lambda _root: str(tmp_path / "missing-aliases.json"))

    config_path = tmp_path / "config" / "modelProvider.json"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(json.dumps({
        "providers": {
            "MyCustom": {
                "type": "openai",
                "model": ["gpt-5.4"],
                "baseUrl": "https://api.openai.com/v1",
                "authMode": "api_key",
                "supportmode": ["chat"],
            }
        }
    }), encoding="utf-8")
    monkeypatch.setenv("AGENTPARK_CONFIG_PATH", str(config_path))

    oauth_cred = {
        "auth_mode": "chatgpt",
        "OPENAI_API_KEY": None,
        "tokens": {
            "id_token": _jwt({
                "email": "user@example.test",
                "https://api.openai.com/auth": {"chatgpt_account_id": "acct-999", "chatgpt_plan_type": "pro"},
            }),
            "access_token": _jwt({"exp": int(time.time()) + 3600}),
            "refresh_token": "refresh-tok",
            "account_id": "acct-999",
        },
        "last_refresh": "2026-01-01T00:00:00Z",
    }
    oauth_acc = save_account("openai", kind="oauth", credential=oauth_cred, identity="user@example.test", activate=True)
    ep = save_custom_endpoint("openai", base_url="https://openrouter.ai/api/v1", label="OpenRouter")
    custom_key = save_account(
        "openai",
        kind="api_key",
        credential={"apiKey": "sk-or-secret"},
        identity="OR Primary",
        alias="OR Primary",
        endpoint_id=ep["id"],
        activate=False,
    )

    loader = ConfigLoader()
    support_list = build_provider_support_list(loader.get_provider_catalog())
    assert [item["id"] for item in support_list] == ["official:openai", "MyCustom"]
    assert support_list[0]["label"] == "OpenAI Codex"
    assert support_list[0]["official"] is True
    assert "OAuth" in support_list[0]["description"]

    cfg_oauth = loader.get_provider_config("official:openai")
    assert cfg_oauth["authMode"] == "codex"
    assert cfg_oauth["authAccountId"] == oauth_acc.id
    assert cfg_oauth["baseUrl"] == "https://chatgpt.com/backend-api/codex"

    # Switch active credential in OpenAI pool to Custom Endpoint Key
    assert set_active_account("openai", custom_key.id) is True
    cfg_custom = loader.get_provider_config("official:openai")
    assert cfg_custom["authMode"] == "api_key"
    assert cfg_custom["authAccountId"] == custom_key.id
    assert cfg_custom["baseUrl"] == "https://openrouter.ai/api/v1"
    assert cfg_custom["apiKey"] == "sk-or-secret"
    assert resolve_provider_model(cfg_custom, "anthropic/claude-sonnet-4-6") == "anthropic/claude-sonnet-4-6"

    schema = provider_selection_schema(loader.get_provider_catalog()["official:openai"])
    assert schema["model"]["type"] == "combobox"

    app = backend.create_app()
    client = TestClient(app, client=("127.0.0.1", 12345))
    providers_resp = client.get("/api/providers")
    assert providers_resp.status_code == 200
    ids = [item["id"] for item in providers_resp.json()["providers"]]
    assert "official:openai" in ids

    template_resp = client.get("/api/nodes/templates/agent_node", params={"provider_id": "official:openai"})
    assert template_resp.status_code == 200
    assert template_resp.json()["schema"]["model"]["type"] == "combobox"
