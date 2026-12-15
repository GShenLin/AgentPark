"""Exercise the settings snapshot, including repeated failures and account switches."""
import json

import pytest

from src import provider_model_discovery as discovery
from src.provider_auth.codex_oauth import RESPONSES_BASE_URL
from src.provider_auth.credentials import ProviderRequestCredentials
from src.provider_limits.provider_limit_view import read_current_provider_limits
from src.providers.curl_types import CurlResponse, CurlTransportError


def configure(path, account):
    provider = {"type": "openai", "model": "configured", "authMode": "codex",
                "authProvider": "openai", "authAccountId": account}
    path.write_text(json.dumps({"providers": {"demo": provider, "other": provider}}), encoding="utf-8")


@pytest.fixture
def documents(monkeypatch, tmp_path):
    config = tmp_path / "modelProvider.json"
    limits = tmp_path / "ProviderLimit.json"
    configure(config, "first")
    monkeypatch.setenv("AGENTPARK_CONFIG_PATH", str(config))
    monkeypatch.setattr(discovery, "_CURL", discovery.CurlHttpTransport())
    monkeypatch.setattr(discovery, "local_client_version", lambda **kw: "0.177.4")
    monkeypatch.setattr(discovery, "resolve_provider_request_credentials", lambda p: ProviderRequestCredentials(
        RESPONSES_BASE_URL, {"Authorization": "Bearer private", "ChatGPT-Account-ID": p["authAccountId"]},
    ))
    limits.write_text(json.dumps({"providers": {
        "demo": {"channels": {"responses": {"tested_at": "earlier", "accessible": False}}},
        "other": {"available_model_ids": ["untouched"]},
    }}), encoding="utf-8")
    return config, limits


def refresh(monkeypatch, response):
    def get(**kwargs):
        if isinstance(response, Exception):
            raise response
        return response

    monkeypatch.setattr(discovery._CURL, "_curl_get_text_once_raw", get)
    result = discovery.run_provider_model_discovery(provider_ids=("demo",))
    assert result["model_refresh_total_providers"] == result["model_refresh_completed_providers"] == 1
    assert result["providers"]["other"] == {"available_model_ids": ["untouched"]}
    assert result["providers"]["demo"]["channels"]["responses"] == {"tested_at": "earlier", "accessible": False}
    view = read_current_provider_limits()["providers"]["demo"]
    assert "binding" not in view["model_discovery"]
    return view


SUCCESS = CurlResponse('{"models":[{"slug":"a"},{"slug":"b"},{"slug":"a"}]}', 200)


def test_last_success_survives_repeated_errors_then_is_replaced(monkeypatch, documents):
    config, limits = documents
    original = config.read_bytes()
    first = refresh(monkeypatch, SUCCESS)
    assert first["available_model_ids"] == ["a", "b"]
    stamp = first["model_discovery"]["tested_at"]
    snapshot = json.loads(limits.read_text(encoding="utf-8"))
    entry = snapshot["providers"]["demo"]
    entry["manual_model_ids"] = ["manual"]
    entry["available_model_ids"].append("manual")
    limits.write_text(json.dumps(snapshot), encoding="utf-8")

    for error, reason in [
        (CurlTransportError("connection timed out"), "timed out"),
        (CurlResponse("private", 503), "HTTP 503: <redacted>"),
        (CurlResponse('{"models":[{"slug":"partial"},{}]}', 200), "slug"),
        (CurlResponse('{"data":[]}', 200), "models list"),
    ]:
        entry = refresh(monkeypatch, error)
        status = entry["model_discovery"]
        assert status["supported"] is False and status["model_count"] == 0
        assert reason in status["reason"] and status["last_success_at"] == stamp
        assert status["client_version_source"] == "local_cli" and status["client_version"] == "0.177.4"
        assert entry["available_model_ids"] == ["a", "b"]
        assert entry["manual_model_ids"] == ["manual"]

    fresh = refresh(monkeypatch, CurlResponse('{"models":[{"slug":"c"}]}', 200))
    assert fresh["available_model_ids"] == ["c"]
    assert fresh["model_discovery"]["supported"] and "last_success_at" not in fresh["model_discovery"]
    empty = refresh(monkeypatch, CurlResponse('{"models":[]}', 200))
    assert empty["model_discovery"]["supported"] and empty["available_model_ids"] == []
    assert config.read_bytes() == original


def test_npm_failure_keeps_only_the_current_account_catalog(monkeypatch, documents):
    config, _ = documents
    refresh(monkeypatch, SUCCESS)
    monkeypatch.setattr(discovery, "local_client_version", lambda **kw: None)

    def unavailable(**kwargs):
        raise CurlTransportError("CRYPT_E_REVOCATION_OFFLINE")

    monkeypatch.setattr(discovery._CURL, "request", unavailable)
    stale = refresh(monkeypatch, None)
    assert stale["available_model_ids"] == ["a", "b"]
    assert stale["model_discovery"]["client_version_source"] == "npm"
    assert "CRYPT_E_REVOCATION_OFFLINE" in stale["model_discovery"]["reason"]
    configure(config, "second")
    changed = read_current_provider_limits()["providers"]["demo"]
    assert "model_discovery" not in changed and changed["available_model_ids"] == ["configured"]
    failed = refresh(monkeypatch, None)
    assert failed["available_model_ids"] == [] and "last_success_at" not in failed["model_discovery"]


def test_different_service_does_not_inherit_catalog(monkeypatch, documents):
    refresh(monkeypatch, SUCCESS)
    monkeypatch.setattr(discovery, "resolve_provider_request_credentials", lambda p: ProviderRequestCredentials(
        "https://other.test", {"Authorization": "Bearer private"},
    ))
    failed = refresh(monkeypatch, CurlResponse("unavailable", 503))
    assert failed["available_model_ids"] == [] and "last_success_at" not in failed["model_discovery"]


@pytest.mark.parametrize("data", ["{", '{"providers": []}'])
def test_damaged_snapshot_is_not_overwritten(documents, data):
    _, limits = documents
    limits.write_text(data, encoding="utf-8")
    with pytest.raises(ValueError):
        discovery.run_provider_model_discovery(provider_ids=("demo",))
    assert limits.read_text(encoding="utf-8") == data
