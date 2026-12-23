import json
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from src.web_backend.provider_auth_api import ProviderAuthApiDomain


def test_provider_auth_api_lists_names_and_adds_alias_without_returning_secrets(monkeypatch, tmp_path):
    from src import workspace_settings

    monkeypatch.setattr(workspace_settings, "get_workspace_root", lambda: str(tmp_path))
    domain = ProviderAuthApiDomain(SimpleNamespace())

    assert domain.get_api_key_aliases() == {"names": []}

    result = domain.add_api_key_alias({"name": "Work", "apiKey": "secret-value"})

    assert result == {"names": ["Work"], "selected": "Work"}
    assert "secret-value" not in repr(result)
    store_path = tmp_path / ".auth" / "api-keys" / "aliases.json"
    assert json.loads(store_path.read_text(encoding="utf-8")) == {"Work": "secret-value"}
    assert domain.get_api_key_aliases() == {"names": ["Work"]}


def test_provider_auth_api_rejects_duplicate_alias(monkeypatch, tmp_path):
    from src import workspace_settings

    monkeypatch.setattr(workspace_settings, "get_workspace_root", lambda: str(tmp_path))
    domain = ProviderAuthApiDomain(SimpleNamespace())
    domain.add_api_key_alias({"name": "Work", "apiKey": "secret-value"})

    with pytest.raises(HTTPException) as exc:
        domain.add_api_key_alias({"name": "Work", "apiKey": "other-secret"})

    assert exc.value.status_code == 409
    assert "already exists" in str(exc.value.detail)


def test_provider_auth_api_rejects_empty_alias_fields(monkeypatch, tmp_path):
    from src import workspace_settings

    monkeypatch.setattr(workspace_settings, "get_workspace_root", lambda: str(tmp_path))
    domain = ProviderAuthApiDomain(SimpleNamespace())

    with pytest.raises(HTTPException) as exc:
        domain.add_api_key_alias({"name": "", "apiKey": ""})

    assert exc.value.status_code == 400
    assert "name is required" in str(exc.value.detail)


def test_provider_auth_api_manages_custom_endpoints_and_keys(monkeypatch, tmp_path):
    monkeypatch.setattr("src.provider_auth.store.get_workspace_root", lambda: str(tmp_path))
    domain = ProviderAuthApiDomain(SimpleNamespace())

    status = domain.add_provider_custom_endpoint("openai", {"baseUrl": "https://relay.example.com/v1/", "label": "Relay"})
    assert len(status["customEndpoints"]) == 1
    endpoint = status["customEndpoints"][0]
    assert endpoint["baseUrl"] == "https://relay.example.com/v1"
    assert endpoint["label"] == "Relay"

    status = domain.add_provider_api_key("openai", {
        "apiKey": "relay-secret-1",
        "alias": "Primary",
        "endpointId": endpoint["id"],
    })
    assert "relay-secret-1" not in repr(status)
    assert len(status["accounts"]) == 1
    assert status["accounts"][0]["endpointId"] == endpoint["id"]
    assert status["accounts"][0]["baseUrl"] == "https://relay.example.com/v1"

    status = domain.update_provider_custom_endpoint("openai", endpoint["id"], {
        "baseUrl": "https://relay.example.com/v2",
        "label": "Relay v2",
    })
    assert status["customEndpoints"][0]["baseUrl"] == "https://relay.example.com/v2"
    assert status["accounts"][0]["baseUrl"] == "https://relay.example.com/v2"

    status = domain.delete_provider_custom_endpoint("openai", endpoint["id"])
    assert status["customEndpoints"] == []
    assert status["accounts"] == []
