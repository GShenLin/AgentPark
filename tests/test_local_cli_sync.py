import json
import time
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.provider_auth import local_cli_sync
from src.provider_auth.local_cli_sync import (
    LocalCliSyncError,
    apply_local_cli_account,
    import_local_cli_account,
    sync_local_cli_credentials,
)
from src.provider_auth.store import get_account, list_accounts, save_account
from src.web_backend.provider_auth_api import ProviderAuthApiDomain
from src.web_backend.route_registry import ApiRouteRegistry


@pytest.fixture
def isolated_env(monkeypatch, tmp_path):
    workspace = tmp_path / "workspace"
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr("src.provider_auth.store.get_workspace_root", lambda: str(workspace))
    monkeypatch.setattr(local_cli_sync.Path, "home", classmethod(lambda cls: home))
    monkeypatch.setattr("src.provider_auth.native_local_accounts.Path.home", classmethod(lambda cls: home))
    return home


def test_claude_import_sync_and_apply_preserves_sibling_keys_and_rotated_tokens(isolated_env):
    exp = int(time.time()) + 3600
    claude_dir = isolated_env / ".claude"
    claude_dir.mkdir()
    cred_path = claude_dir / ".credentials.json"
    profile_path = isolated_env / ".claude.json"

    cred_path.write_text(
        json.dumps({
            "mcpOAuth": {"server1": {"token": "keep-me"}},
            "claudeAiOauth": {
                "accessToken": "claude-a-rotated",
                "refreshToken": "claude-a-refresh-rotated",
                "expiresAt": exp * 1000,
                "scopes": ["user:inference", "user:profile"],
                "subscriptionType": "max",
            },
        }),
        encoding="utf-8",
    )
    profile_path.write_text(
        json.dumps({
            "theme": "dark",
            "oauthAccount": {
                "accountUuid": "uuid-a",
                "emailAddress": "alice@example.com",
                "organizationName": "Alpha",
            },
        }),
        encoding="utf-8",
    )

    imported = import_local_cli_account("claude")
    assert imported["sourcePath"] == str(cred_path)
    acct_a = get_account("anthropic", imported["accountId"])
    assert acct_a is not None
    assert acct_a.credential["accessToken"] == "claude-a-rotated"
    assert acct_a.credential["expiresAt"] == exp

    # Add a second Claude account directly via AgentPark OAuth store (no cliAccountProfile).
    acct_b = save_account(
        "anthropic",
        kind="oauth",
        credential={
            "accessToken": "claude-b-access",
            "refreshToken": "claude-b-refresh",
            "expiresAt": exp + 1800,
            "identity": "uuid-b",
            "email": "bob@example.com",
        },
        identity="uuid-b",
        alias="bob@example.com",
        activate=False,
    )

    # Simulate Claude CLI rotating Account A's token before switching to Account B.
    cred_doc = json.loads(cred_path.read_text(encoding="utf-8"))
    cred_doc["claudeAiOauth"]["refreshToken"] = "claude-a-newest-refresh"
    cred_path.write_text(json.dumps(cred_doc), encoding="utf-8")

    applied = apply_local_cli_account("claude", account_id=acct_b.id)
    assert applied == {"accountId": acct_b.id, "targetPath": str(cred_path)}
    assert get_account("anthropic").id == acct_b.id
    # Account A's rotated token was preserved in .auth/anthropic.
    assert get_account("anthropic", acct_a.id).credential["refreshToken"] == "claude-a-newest-refresh"

    # Local files updated cleanly while preserving unrelated keys.
    written_cred = json.loads(cred_path.read_text(encoding="utf-8"))
    assert written_cred["mcpOAuth"] == {"server1": {"token": "keep-me"}}
    assert written_cred["claudeAiOauth"]["accessToken"] == "claude-b-access"
    assert written_cred["claudeAiOauth"]["expiresAt"] == (exp + 1800) * 1000

    written_profile = json.loads(profile_path.read_text(encoding="utf-8"))
    assert written_profile["theme"] == "dark"
    assert written_profile["oauthAccount"]["emailAddress"] == "bob@example.com"
    assert written_profile["oauthAccount"]["accountUuid"] == "uuid-b"

    # Syncing Account A while local CLI is logged into Account B must be rejected.
    with pytest.raises(LocalCliSyncError, match="不一致"):
        sync_local_cli_credentials("claude", account_id=acct_a.id)


def test_kimi_import_and_apply_roundtrip(isolated_env):
    exp = int(time.time()) + 3600
    cred_dir = isolated_env / ".kimi" / "credentials"
    cred_dir.mkdir(parents=True)
    cred_file = cred_dir / "kimi-code.json"
    cred_file.write_text(
        json.dumps({
            "access_token": "kimi-a-access",
            "refresh_token": "kimi-a-refresh",
            "expires_at": float(exp),
            "email": "kimi-a@example.com",
            "scope": "kimi-code",
            "token_type": "Bearer",
        }),
        encoding="utf-8",
    )

    imported = import_local_cli_account("kimi_cli")
    acct_a = get_account("kimi", imported["accountId"])
    assert acct_a is not None
    assert acct_a.credential["accessToken"] == "kimi-a-access"

    acct_b = save_account(
        "kimi",
        kind="oauth",
        credential={
            "accessToken": "kimi-b-access",
            "refreshToken": "kimi-b-refresh",
            "expiresAt": exp + 600,
            "identity": "kimi-b@example.com",
            "email": "kimi-b@example.com",
        },
        identity="kimi-b@example.com",
        activate=False,
    )

    # Rotate local Kimi token for A, then apply B.
    cred_file.write_text(
        json.dumps({
            "access_token": "kimi-a-access-v2",
            "refresh_token": "kimi-a-refresh-v2",
            "expires_at": float(exp + 120),
            "email": "kimi-a@example.com",
        }),
        encoding="utf-8",
    )
    apply_local_cli_account("kimi_cli", account_id=acct_b.id)

    assert get_account("kimi").id == acct_b.id
    assert get_account("kimi", acct_a.id).credential["refreshToken"] == "kimi-a-refresh-v2"
    written = json.loads(cred_file.read_text(encoding="utf-8"))
    assert written["access_token"] == "kimi-b-access"
    assert written["refresh_token"] == "kimi-b-refresh"
    assert written["email"] == "kimi-b@example.com"


def test_gemini_cli_import_and_apply_rotates_google_accounts(isolated_env):
    gemini_dir = isolated_env / ".gemini"
    gemini_dir.mkdir()
    oauth_path = gemini_dir / "oauth_creds.json"
    accounts_path = gemini_dir / "google_accounts.json"

    # Missing oauth_creds.json is explicitly reported instead of silently importing partial metadata.
    accounts_path.write_text(json.dumps({"active": "g1@example.com", "old": []}), encoding="utf-8")
    with pytest.raises(LocalCliSyncError, match="oauth_creds.json"):
        import_local_cli_account("gemini_cli")

    oauth_path.write_text(json.dumps({"access_token": "gem-1-at", "refresh_token": "gem-1-rt"}), encoding="utf-8")
    first = import_local_cli_account("gemini_cli")

    # Log in second account locally and import it.
    oauth_path.write_text(json.dumps({"access_token": "gem-2-at", "refresh_token": "gem-2-rt"}), encoding="utf-8")
    accounts_path.write_text(json.dumps({"active": "g2@example.com", "old": ["g1@example.com"]}), encoding="utf-8")
    second = import_local_cli_account("gemini_cli")
    assert len(list_accounts("gemini-cli")) == 2
    assert first["accountId"] != second["accountId"]

    # Switch back to first account and verify both oauth_creds.json and google_accounts.json update.
    apply_local_cli_account("gemini_cli", account_id=first["accountId"])
    assert get_account("gemini-cli").id == first["accountId"]
    assert json.loads(oauth_path.read_text(encoding="utf-8"))["refresh_token"] == "gem-1-rt"
    assert json.loads(accounts_path.read_text(encoding="utf-8")) == {
        "active": "g1@example.com",
        "old": ["g2@example.com"],
    }


def test_qwen_code_import_sync_and_apply(isolated_env):
    qwen_dir = isolated_env / ".qwen"
    qwen_dir.mkdir()
    oauth_path = qwen_dir / "oauth_creds.json"
    oauth_path.write_text(
        json.dumps({"access_token": "q1-at", "refresh_token": "q1-rt", "email": "q1@example.com"}),
        encoding="utf-8",
    )
    first = import_local_cli_account("qwen_code")

    oauth_path.write_text(
        json.dumps({"access_token": "q2-at", "refresh_token": "q2-rt", "email": "q2@example.com"}),
        encoding="utf-8",
    )
    second = import_local_cli_account("qwen_code")
    assert len(list_accounts("qwen-code")) == 2

    # Sync updated token for second account.
    oauth_path.write_text(
        json.dumps({"access_token": "q2-at-new", "refresh_token": "q2-rt-new", "email": "q2@example.com"}),
        encoding="utf-8",
    )
    sync_local_cli_credentials("qwen_code", account_id=second["accountId"])
    assert get_account("qwen-code", second["accountId"]).credential["oauthCreds"]["access_token"] == "q2-at-new"

    # Apply first account back to local Qwen CLI.
    apply_local_cli_account("qwen_code", account_id=first["accountId"])
    assert get_account("qwen-code").id == first["accountId"]
    assert json.loads(oauth_path.read_text(encoding="utf-8"))["access_token"] == "q1-at"


def test_unified_local_account_routes_enforce_local_access_and_return_no_secrets(isolated_env, monkeypatch):
    exp = int(time.time()) + 3600
    qwen_dir = isolated_env / ".qwen"
    qwen_dir.mkdir()
    (qwen_dir / "oauth_creds.json").write_text(
        json.dumps({"access_token": "top-secret-qwen", "refresh_token": "top-secret-rt", "email": "q@example.com", "expiry_date": exp * 1000}),
        encoding="utf-8",
    )

    domain = ProviderAuthApiDomain(SimpleNamespace())
    app = FastAPI()
    core = SimpleNamespace(provider_auth_api=domain)
    for method, path, resolver in ApiRouteRegistry.ROUTES:
        if path.startswith("/api/harness-auth/local-accounts/{target_id}/"):
            getattr(app, method)(path)(resolver(core))

    with TestClient(app) as client:
        monkeypatch.setattr("src.web_backend.provider_auth_api.is_local_desktop_request", lambda _req: False)
        assert client.post("/api/harness-auth/local-accounts/qwen_code/import-local").status_code == 403
        assert client.post("/api/harness-auth/local-accounts/qwen_code/sync-local", json={}).status_code == 403
        assert client.post("/api/harness-auth/local-accounts/qwen_code/apply", json={}).status_code == 403

        monkeypatch.setattr("src.web_backend.provider_auth_api.is_local_desktop_request", lambda _req: True)
        assert client.post("/api/harness-auth/local-accounts/unknown/import-local").status_code == 404

        imported = client.post("/api/harness-auth/local-accounts/qwen_code/import-local")
        assert imported.status_code == 200
        assert "top-secret-qwen" not in imported.text
        assert "top-secret-rt" not in imported.text
        body = imported.json()
        assert body["localAccount"]["account"] == "q@example.com"
        assert len(body["status"]["accounts"]) == 1

        applied = client.post("/api/harness-auth/local-accounts/qwen_code/apply", json={"accountId": body["accountId"]})
        assert applied.status_code == 200
        assert "top-secret-qwen" not in applied.text
        assert applied.json()["status"]["activeAccountId"] == body["accountId"]
