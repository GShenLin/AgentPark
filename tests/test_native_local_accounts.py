import base64
import json
import time
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from src.harness.antigravity_usage import (
    AntigravityUsageError,
    parse_antigravity_usage_payload,
    read_antigravity_usage,
)
from src.provider_auth import native_local_accounts as local_accounts
from src.web_backend.provider_auth_api import ProviderAuthApiDomain


def _make_jwt(payload: dict) -> str:
    header = base64.urlsafe_b64encode(json.dumps({"alg": "none"}).encode()).decode().rstrip("=")
    body = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
    return f"{header}.{body}.sig"


def test_parse_antigravity_usage_payload_normalizes_and_strips_secrets():
    payload = {
        "tier": {"name": "Google AI Ultra"},
        "email": "user@example.com",
        "accessToken": "should-not-leak",
        "quotas": [
            {"name": "Gemini", "remainingFraction": 0.75, "resetAt": "2026-12-08T00:00:00Z"},
            {"name": "Claude", "usedPercent": 40, "status": "ok"},
        ],
    }
    result = parse_antigravity_usage_payload(payload, checked_at=1700000000)
    assert result["checkedAt"] == 1700000000
    assert result["tier"] == "Google AI Ultra"
    assert result["email"] == "user@example.com"
    assert len(result["items"]) == 2
    assert result["items"][0]["label"] == "Gemini"
    assert result["items"][0]["remainingPercent"] == 75.0
    assert result["items"][0]["usedPercent"] == 25.0
    assert result["items"][1]["remainingPercent"] == 60.0
    assert "accessToken" not in result["raw"]


def test_read_antigravity_usage_propagates_cli_error(monkeypatch):
    from contextlib import nullcontext
    import src.harness.antigravity_usage as mod

    monkeypatch.setattr(mod, "runtime_lease", lambda _name: nullcontext())
    monkeypatch.setattr(mod, "command_argv", lambda _name: ["agy"])
    monkeypatch.setattr(
        mod.subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(returncode=1, stdout="", stderr="Eligibility check failed"),
    )
    with pytest.raises(AntigravityUsageError, match="Eligibility check failed"):
        read_antigravity_usage()


def test_local_accounts_read_metadata_without_leaking_tokens(tmp_path, monkeypatch):
    monkeypatch.setattr(local_accounts.Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.delenv("CODEX_HOME", raising=False)
    monkeypatch.setattr(local_accounts, "_cli_installed", lambda _h, _e: True)

    exp = int(time.time()) + 3600
    id_token = _make_jwt({
        "sub": "user-sub-1",
        "email": "codex@example.com",
        "https://api.openai.com/auth": {"chatgpt_plan_type": "pro", "chatgpt_account_id": "acct_1234567890"},
    })
    access_token = _make_jwt({
        "sub": "user-sub-1",
        "exp": exp,
        "https://api.openai.com/auth": {"chatgpt_account_id": "acct_1234567890"},
    })
    codex_dir = tmp_path / ".codex"
    codex_dir.mkdir()
    (codex_dir / "auth.json").write_text(
        json.dumps({
            "auth_mode": "chatgpt",
            "tokens": {
                "id_token": id_token,
                "access_token": access_token,
                "refresh_token": "super-secret-refresh-token",
                "account_id": "acct_1234567890",
            },
        }),
        encoding="utf-8",
    )

    (tmp_path / ".claude.json").write_text(
        json.dumps({
            "oauthAccount": {
                "emailAddress": "claude@example.com",
                "organizationName": "Acme",
                "billingType": "stripe_subscription",
                "hasExtraUsageEnabled": True,
            }
        }),
        encoding="utf-8",
    )
    claude_dir = tmp_path / ".claude"
    claude_dir.mkdir()
    (claude_dir / ".credentials.json").write_text(
        json.dumps({
            "claudeAiOauth": {
                "accessToken": "claude-secret-token",
                "subscriptionType": "max",
                "rateLimitTier": "default_claude_max_5x",
                "expiresAt": exp * 1000,
            }
        }),
        encoding="utf-8",
    )

    gemini_dir = tmp_path / ".gemini"
    gemini_dir.mkdir()
    (gemini_dir / "google_accounts.json").write_text(
        json.dumps({"active": "gemini@example.com", "old": ["old@example.com"]}),
        encoding="utf-8",
    )
    (gemini_dir / "settings.json").write_text(
        json.dumps({"security": {"auth": {"selectedType": "oauth-personal"}}}),
        encoding="utf-8",
    )

    qwen_dir = tmp_path / ".qwen"
    qwen_dir.mkdir()
    (qwen_dir / "oauth_creds.json").write_text(
        json.dumps({"access_token": "qwen-secret", "email": "qwen@example.com", "expiry_date": exp * 1000}),
        encoding="utf-8",
    )

    kimi_creds = tmp_path / ".kimi" / "credentials"
    kimi_creds.mkdir(parents=True)
    (kimi_creds / "default.json").write_text(
        json.dumps({"access_token": "kimi-secret", "email": "kimi@example.com", "expires_at": exp}),
        encoding="utf-8",
    )

    items = {item["id"]: item for item in local_accounts.list_local_accounts()}
    serialized = json.dumps(items)
    for secret in ("super-secret-refresh-token", "claude-secret-token", "qwen-secret", "kimi-secret", access_token):
        assert secret not in serialized

    assert items["codex"]["loggedIn"] is True
    assert items["codex"]["account"] == "codex@example.com"
    assert items["codex"]["plan"] == "pro"
    assert items["codex"]["supportsUsage"] is True

    assert items["claude"]["loggedIn"] is True
    assert items["claude"]["account"] == "claude@example.com"
    assert items["claude"]["plan"] == "max"

    assert items["gemini_cli"]["loggedIn"] is True
    assert items["gemini_cli"]["account"] == "gemini@example.com"
    assert items["gemini_cli"]["authMode"] == "oauth-personal"

    assert items["qwen_code"]["loggedIn"] is True
    assert items["qwen_code"]["account"] == "qwen@example.com"

    assert items["kimi_cli"]["loggedIn"] is True
    assert items["kimi_cli"]["account"] == "kimi@example.com"


def test_read_local_codex_quota_uses_local_credential_headers(tmp_path, monkeypatch):
    monkeypatch.setattr(local_accounts.Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.delenv("CODEX_HOME", raising=False)
    exp = int(time.time()) + 3600
    id_token = _make_jwt({
        "sub": "sub-1",
        "email": "codex@example.com",
        "https://api.openai.com/auth": {"chatgpt_account_id": "acct_1"},
    })
    access_token = _make_jwt({"sub": "sub-1", "exp": exp, "https://api.openai.com/auth": {"chatgpt_account_id": "acct_1"}})
    codex_dir = tmp_path / ".codex"
    codex_dir.mkdir()
    (codex_dir / "auth.json").write_text(
        json.dumps({
            "auth_mode": "chatgpt",
            "tokens": {
                "id_token": id_token,
                "access_token": access_token,
                "refresh_token": "rt",
                "account_id": "acct_1",
            },
        }),
        encoding="utf-8",
    )

    seen_headers = {}

    def fake_quota(headers):
        seen_headers.update(headers)
        return {"windows": [{"id": "primary_window", "remainingPercent": 88.0, "windowSeconds": 18000, "resetsAt": exp}], "checkedAt": 123}

    monkeypatch.setattr(local_accounts, "read_codex_quota_for_headers", fake_quota)
    quota = local_accounts.read_local_codex_quota()
    assert seen_headers["Authorization"] == f"Bearer {access_token}"
    assert seen_headers["ChatGPT-Account-ID"] == "acct_1"
    assert quota["windows"][0]["remainingPercent"] == 88.0


def test_local_native_account_endpoints_enforce_local_desktop_access(monkeypatch):
    import src.web_backend.provider_auth_api as api_mod

    domain = ProviderAuthApiDomain(core=SimpleNamespace())
    monkeypatch.setattr(api_mod, "is_local_desktop_request", lambda _req: False)
    with pytest.raises(HTTPException) as exc:
        domain.list_local_native_accounts(SimpleNamespace())
    assert exc.value.status_code == 403

    with pytest.raises(HTTPException) as exc2:
        domain.antigravity_account_usage(SimpleNamespace())
    assert exc2.value.status_code == 403
