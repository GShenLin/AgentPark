import json
from types import SimpleNamespace

import pytest

from src.provider_auth import ark_cli, ark_models
from src.provider_model_discovery import discover_provider_models


TRN = "trn:iam::123:user/alice"
PROVIDER = {"type": "doubao", "authMode": "oauth", "authAccountId": "bound"}
WHOAMI = ["auth", "whoami", "--profile", "work", "--format", "json"]
RESOURCES = ["resources", "list", "--profile", "work", "--modality", "text", "--format", "json"]


def cli_result(payload):
    return SimpleNamespace(returncode=0, stdout=json.dumps(payload))


@pytest.mark.parametrize("returned_profile", ["work", "default"])
def test_ark_discovery_lists_only_invocable_bound_profile_models(monkeypatch, returned_profile):
    def get_account(provider, account):
        assert (provider, account) == ("doubao", "bound")
        return SimpleNamespace(kind="oauth", credential={"profile": "work", "trn": TRN})

    calls = []

    def run_arkcli(args, *, timeout):
        calls.append(args)
        assert 0 < timeout <= 2
        if args == WHOAMI:
            return cli_result({"logged_in": True, "trn": TRN})
        assert args == RESOURCES
        return cli_result({
            "profile": returned_profile,
            "items": [
                {"id": "endpoint-1", "invocable": True},
                {"id": "unavailable", "invocable": False},
            ],
        })

    monkeypatch.setattr(ark_models, "get_account", get_account)
    monkeypatch.setattr(ark_cli, "_run_arkcli", run_arkcli)
    result = discover_provider_models(PROVIDER, timeout_seconds=2)
    assert calls == [WHOAMI, RESOURCES]
    assert result["supported"] is (returned_profile == "work")
    assert result["model_ids"] == (["endpoint-1"] if returned_profile == "work" else [])
    if returned_profile != "work":
        assert "配置与绑定账号不一致" in result["reason"]


def test_ark_discovery_never_uses_active_cli_profile_for_unlinked_account(monkeypatch):
    monkeypatch.setattr(ark_models, "get_account", lambda *args: SimpleNamespace(kind="oauth", credential={"trn": TRN}))
    monkeypatch.setattr(ark_cli, "_run_arkcli", lambda *args, **kwargs: pytest.fail("Unexpected CLI call"))
    result = discover_provider_models(PROVIDER, timeout_seconds=2)
    assert result["supported"] is False
    assert result["model_ids"] == []
    assert "无需填写 API Key" in result["reason"]
    assert not result["reason"].startswith(("ValueError:", "ArkOAuthError:"))


@pytest.mark.parametrize("identity, reason", [
    ({"logged_in": True, "trn": "trn:iam::123:user/bob"}, "登录身份与绑定账号不一致"),
    ({"logged_in": False}, "登录已失效或未完成"),
])
def test_ark_discovery_checks_profile_identity_before_listing(monkeypatch, identity, reason):
    monkeypatch.setattr(ark_models, "get_account", lambda *args: SimpleNamespace(
        kind="oauth", credential={"profile": "work", "trn": TRN},
    ))

    def run_arkcli(args, *, timeout):
        assert args == WHOAMI
        return cli_result(identity)

    monkeypatch.setattr(ark_cli, "_run_arkcli", run_arkcli)
    result = discover_provider_models(PROVIDER, timeout_seconds=2)
    assert result["supported"] is False
    assert result["model_ids"] == []
    assert reason in result["reason"]
