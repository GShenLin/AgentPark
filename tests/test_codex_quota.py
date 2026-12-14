from types import SimpleNamespace
from unittest.mock import Mock

from src.provider_auth import codex_quota
from src.providers.curl_types import CurlResponse


def test_quota_uses_requested_account_and_exposes_only_normalized_windows(monkeypatch):
    calls = []

    def credentials(config):
        assert config["authAccountId"] == "0123456789ab"
        return SimpleNamespace(headers={"Authorization": "Bearer test-token"})

    payload = {
        "account_id": "private-upstream-id",
        "rate_limit": {
            "primary_window": {"used_percent": 27.5, "limit_window_seconds": 18000, "reset_at": 1796000000},
            "secondary_window": None,
        },
    }
    response = SimpleNamespace(json=lambda: payload)

    def request(_self, **kwargs):
        calls.append(kwargs)
        return SimpleNamespace(raise_for_status=lambda: response)

    monkeypatch.setattr(codex_quota, "get_account", lambda *_: SimpleNamespace(kind="oauth"))
    monkeypatch.setattr(codex_quota, "resolve_provider_request_credentials", credentials)
    monkeypatch.setattr(codex_quota.CurlHttpTransport, "request", request)
    result = codex_quota.read_codex_quota("0123456789ab")
    assert set(result) == {"windows", "checkedAt"}
    assert result["windows"] == [{
        "id": "primary_window", "remainingPercent": 72.5,
        "windowSeconds": 18000, "resetsAt": 1796000000,
    }]
    assert calls[0]["url"] == "https://chatgpt.com/backend-api/wham/usage"
    assert not calls[0]["follow_redirects"]


def test_rejected_access_token_is_refreshed_for_the_same_account(monkeypatch):
    unauthorized = codex_quota.CurlHttpError(CurlResponse("", 401))
    request = Mock(side_effect=[unauthorized, {}])
    credentials = Mock(side_effect=[
        SimpleNamespace(headers={"Authorization": "Bearer old"}),
        SimpleNamespace(headers={"Authorization": "Bearer new"}),
    ])
    monkeypatch.setattr(codex_quota, "get_account", lambda *_: SimpleNamespace(kind="oauth"))
    monkeypatch.setattr(codex_quota, "_request_quota", request)
    monkeypatch.setattr(codex_quota, "resolve_provider_request_credentials", credentials)

    assert codex_quota.read_codex_quota("0123456789ab")["windows"] == []
    initial, retry = credentials.call_args_list
    assert retry.args == initial.args
    assert initial.args[0]["authAccountId"] == "0123456789ab"
    assert retry.kwargs == {"rejected_access_token": "old"}
    request.assert_called_with({"Authorization": "Bearer new"})
