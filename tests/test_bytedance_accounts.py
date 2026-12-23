import json
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.config_loader import ConfigLoader
from src.provider_auth import ark_cli, ark_oauth, doubao_cli_auth, local_cli_sync, service
from src.provider_auth.credentials import resolve_provider_request_credentials
from src.provider_auth.local_cli_sync import (
    apply_local_cli_account,
    import_local_cli_account,
    start_local_cli_login,
)
from src.provider_auth.native_local_accounts import read_local_account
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
    monkeypatch.setattr("src.provider_auth.ark_cli.Path.home", classmethod(lambda cls: home))
    monkeypatch.setattr("src.provider_auth.doubao_cli_auth.Path.home", classmethod(lambda cls: home))
    monkeypatch.delenv("ARKCLI_HOME", raising=False)
    return home


@pytest.mark.parametrize("legacy_binding", [False, True])
def test_ark_cli_inspection_two_phase_login_sync_and_provider_credentials(isolated_env, monkeypatch, legacy_binding):
    identity = "trn:iam::2100001:user/volc-alice"
    if legacy_binding:
        old = save_account(
            "doubao", kind="oauth", credential={"trn": identity, "accessToken": "legacy"},
            identity=identity, alias="Existing Ark account",
        )
    ark_home = isolated_env / ".arkcli"
    ark_home.mkdir()
    (ark_home / "config.yaml").write_text(
        "default_profile: prod-beijing\n"
        "profiles:\n"
        "  prod-beijing:\n"
        "    type: platform\n"
        "    region: cn-beijing\n"
        "    project: default\n"
        "    default_api_key: ark-secret-key-001\n",
        encoding="utf-8",
    )

    monkeypatch.setattr(ark_cli, "arkcli_executable", lambda: "arkcli")
    invoked: list[list[str]] = []

    def fake_run_arkcli(args, *, timeout=15.0):
        invoked.append(list(args))
        if args == ["auth", "status", "--format", "json"]:
            return SimpleNamespace(
                returncode=0,
                stdout=json.dumps({
                    "logged_in": True,
                    "auth_method": "sso",
                    "volc_sso": {"identity": {"name": "volc-alice", "account_id": "2100001", "trn": "trn:iam::2100001:user/volc-alice"}},
                    "active_profile": {"name": "prod-beijing", "type": "platform", "region": "cn-beijing", "project": "default"},
                    "ark_api_key": {"key": "ark-****001", "status": "active"},
                }),
                stderr="",
            )
        if args in (
            ["auth", "whoami", "--format", "json"],
            ["auth", "whoami", "--profile", "prod-beijing", "--format", "json"],
        ):
            return SimpleNamespace(
                returncode=0,
                stdout=json.dumps({
                    "logged_in": True,
                    "auth_method": "sso",
                    "name": "volc-alice",
                    "account_id": "2100001",
                    "trn": "trn:iam::2100001:user/volc-alice",
                    "project_name": "default",
                    "region": "cn-beijing",
                }),
                stderr="",
            )
        if args == ["auth", "login", "volc-sso", "--no-browser", "--format", "json"]:
            return SimpleNamespace(
                returncode=0,
                stdout=json.dumps({
                    "stage": "authorize_pending",
                    "method": "sso_no_browser",
                    "authorize_url": "https://signin.volcengine.com/authorize/oauth/authorize?client_id=cross",
                    "expires_in_sec": 600,
                }),
                stderr="",
            )
        if args == ["auth", "login", "volc-sso", "--no-browser", "--code", "base64-code-xyz", "--format", "json"]:
            return SimpleNamespace(returncode=0, stdout='{"auth_method":"sso_no_browser"}', stderr="")
        if args[:2] == ["profile", "use"]:
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        raise AssertionError(f"Unexpected arkcli args: {args}")

    monkeypatch.setattr(ark_cli, "_run_arkcli", fake_run_arkcli)
    manager = ark_oauth.ArkLoginManager()
    monkeypatch.setattr(ark_oauth, "login_manager", manager)

    local_status = read_local_account("ark_cli")
    assert local_status["cliInstalled"] is True
    assert local_status["loggedIn"] is True
    assert local_status["account"] == "volc-alice"
    assert local_status["plan"] == "platform"
    assert "ark-secret-key-001" not in json.dumps(local_status)

    started = service.start_login("doubao")
    assert started["started"] is True
    assert started["manualCode"] is True
    assert started["authUrl"].startswith("https://signin.volcengine.com/authorize/oauth/authorize")

    completed = service.submit_login_code("doubao", "base64-code-xyz")
    assert completed["authorized"] is True
    assert len(completed["accounts"]) == 1
    assert completed["accounts"][0]["identity"] == identity
    linked = get_account("doubao", completed["activeAccountId"])
    assert linked is not None and linked.credential["profile"] == "prod-beijing"
    if legacy_binding:
        assert linked.id == old.id
        assert linked.alias == "Existing Ark account"

    creds = resolve_provider_request_credentials({
        "type": "doubao",
        "authMode": "oauth",
        "authProvider": "doubao",
        "baseUrl": "https://ark.cn-beijing.volces.com/api/v3/",
    })
    assert creds.base_url == "https://ark.cn-beijing.volces.com/api/v3"
    assert creds.headers == {"Authorization": "Bearer ark-secret-key-001"}

    loader = ConfigLoader.__new__(ConfigLoader)
    validated = loader._validate_provider_config(
        "doubao-sso",
        {
            "type": "doubao",
            "model": "doubao-seed-1-6",
            "baseUrl": "https://ark.cn-beijing.volces.com/api/v3",
            "authMode": "oauth",
            "authProvider": "doubao",
            "supportmode": ["chat"],
        },
        require_api_key=True,
    )
    assert validated["authMode"] == "oauth"
    assert validated["apiKey"] == "ark-secret-key-001"

    applied = apply_local_cli_account("ark_cli", account_id=completed["activeAccountId"])
    assert applied["accountId"] == completed["activeAccountId"]
    assert ["profile", "use", "prod-beijing"] in invoked


def test_doubao_cli_inspection_sync_apply_and_login_route(isolated_env, monkeypatch):
    doubao_home = isolated_env / ".doubao"
    doubao_home.mkdir()
    auth_file = doubao_home / "auth.json"
    auth_file.write_text(
        json.dumps({"user_id": "db-u1", "nickname": "豆包用户A", "session_token": "secret-session-token"}),
        encoding="utf-8",
    )

    monkeypatch.setattr(doubao_cli_auth, "doubao_cli_executable", lambda: "doubao")
    monkeypatch.setattr(
        doubao_cli_auth,
        "_run_doubao_cli",
        lambda args, timeout=12.0: SimpleNamespace(
            returncode=0,
            stdout=json.dumps({"logged_in": True, "user_id": "db-u1", "nickname": "豆包用户A"}),
            stderr="",
        ),
    )

    local_status = read_local_account("doubao_cli")
    assert local_status["cliInstalled"] is True
    assert local_status["loggedIn"] is True
    assert local_status["account"] == "豆包用户A"
    assert "secret-session-token" not in json.dumps(local_status)

    imported = import_local_cli_account("doubao_cli")
    assert imported["sourcePath"] == str(auth_file)
    assert len(list_accounts("doubao-cli")) == 1

    acct_b = save_account(
        "doubao-cli",
        kind="oauth",
        credential={
            "identity": "db-u2",
            "account": "豆包用户B",
            "authMode": "doubao_account",
            "cliFileName": "auth.json",
            "cliPayload": {"user_id": "db-u2", "nickname": "豆包用户B", "session_token": "secret-b"},
        },
        identity="db-u2",
        alias="豆包用户B",
        activate=False,
    )
    apply_local_cli_account("doubao_cli", account_id=acct_b.id)
    assert get_account("doubao-cli").id == acct_b.id
    assert json.loads(auth_file.read_text(encoding="utf-8"))["user_id"] == "db-u2"

    # Verify login launcher endpoint enforces local-only access and returns no secrets
    monkeypatch.setattr(
        local_cli_sync.doubao_cli_login_manager,
        "start",
        lambda: {"started": True, "running": True, "message": "已打开豆包 CLI 登录窗口"},
    )
    assert start_local_cli_login("doubao_cli")["started"] is True

    domain = ProviderAuthApiDomain(SimpleNamespace())
    app = FastAPI()
    core = SimpleNamespace(provider_auth_api=domain)
    for method, path, resolver in ApiRouteRegistry.ROUTES:
        if path.startswith("/api/harness-auth/local-accounts/{target_id}/"):
            getattr(app, method)(path)(resolver(core))

    with TestClient(app) as client:
        monkeypatch.setattr("src.web_backend.provider_auth_api.is_local_desktop_request", lambda _req: False)
        assert client.post("/api/harness-auth/local-accounts/doubao_cli/login").status_code == 403

        monkeypatch.setattr("src.web_backend.provider_auth_api.is_local_desktop_request", lambda _req: True)
        resp = client.post("/api/harness-auth/local-accounts/doubao_cli/login")
        assert resp.status_code == 200
        assert "secret-session-token" not in resp.text
        assert "secret-b" not in resp.text
        assert resp.json()["started"] is True


def test_ark_login_requires_cli_without_creating_an_unlinked_account(isolated_env, monkeypatch):
    monkeypatch.setattr(ark_cli, "arkcli_command_argv", lambda **_: None)
    with pytest.raises(service.ProviderAuthorizationError, match="arkcli"):
        service.start_login("doubao")
    assert list_accounts("doubao") == []


def test_ark_legacy_expired_oidc_account_reports_clear_reauth_error_without_network(isolated_env, monkeypatch):
    from src.providers.curl_transport import CurlHttpTransport

    monkeypatch.setattr(
        CurlHttpTransport,
        "request",
        lambda *args, **kwargs: pytest.fail("Legacy Volcengine OIDC refresh endpoint must not be called"),
    )
    identity = "trn:iam::2102879424:root"
    save_account(
        "doubao",
        kind="oauth",
        credential={
            "accessToken": "expired-access",
            "idToken": "expired-id",
            "refreshToken": "invalid-refresh",
            "clientId": "trn:signin:::devtools/same-device",
            "expiresAt": 1,
            "identity": identity,
            "name": "FireChicken",
            "accountId": "2102879424",
            "trn": identity,
            "authMethod": "sso",
        },
        identity=identity,
        alias="FireChicken",
    )

    status = service.provider_status("doubao")
    assert status["authorized"] is False
    assert "未关联本机 Ark CLI 配置" in status["error"]
    assert "refresh_token" not in status["error"]

    with pytest.raises(ark_cli.ArkOAuthError, match="未关联本机 Ark CLI 配置"):
        resolve_provider_request_credentials({
            "type": "doubao",
            "authMode": "oauth",
            "authProvider": "doubao",
            "baseUrl": "https://ark.cn-beijing.volces.com/api/v3",
        })


def test_ark_oauth_account_with_api_key_ignores_stale_oidc_fields(isolated_env, monkeypatch):
    from src.providers.curl_transport import CurlHttpTransport

    monkeypatch.setattr(
        CurlHttpTransport,
        "request",
        lambda *args, **kwargs: pytest.fail("Volcengine OIDC refresh endpoint must not be called"),
    )
    identity = "trn:iam::2102879424:root"
    save_account(
        "doubao",
        kind="oauth",
        credential={
            "refreshToken": "stale-refresh",
            "expiresAt": 1,
            "identity": identity,
            "trn": identity,
            "apiKey": "ark-direct-key-123",
        },
        identity=identity,
        alias="FireChicken",
    )

    status = service.provider_status("doubao")
    assert status["authorized"] is True
    assert status["error"] == ""

    creds = resolve_provider_request_credentials({
        "type": "doubao",
        "authMode": "oauth",
        "authProvider": "doubao",
        "baseUrl": "https://ark.cn-beijing.volces.com/api/v3/",
    })
    assert creds.headers == {"Authorization": "Bearer ark-direct-key-123"}


def test_ark_and_doubao_clis_registered_in_harness_registry_and_managed_argv_preferred(monkeypatch):
    from src.harness.registry import DESCRIPTORS, INSTALLATIONS, descriptor

    ark_spec = descriptor("ark_cli")
    doubao_spec = descriptor("doubao_cli")
    assert ark_spec in INSTALLATIONS and ark_spec not in DESCRIPTORS
    assert doubao_spec in INSTALLATIONS and doubao_spec not in DESCRIPTORS
    assert ark_spec.package == "@volcengine/ark-cli" and ark_spec.executable == "arkcli"
    assert doubao_spec.package == "@bytedance/doubao-cli" and doubao_spec.executable == "doubao"

    monkeypatch.setattr(ark_cli, "managed_argv", lambda hid: ["node", "/managed/arkcli/run.js"] if hid == "ark_cli" else None)
    assert ark_cli.arkcli_command_argv() == ["node", "/managed/arkcli/run.js"]
    monkeypatch.setattr(doubao_cli_auth, "managed_argv", lambda hid: ["node", "/managed/doubao/run.cjs"] if hid == "doubao_cli" else None)
    assert doubao_cli_auth.doubao_cli_command_argv() == ["node", "/managed/doubao/run.cjs"]
