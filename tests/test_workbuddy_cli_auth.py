from contextlib import nullcontext
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from src.harness import install_manager
from src.harness.acp_client import AcpRemoteError
from src.provider_auth import workbuddy_cli_auth as workbuddy
from src.web_backend import provider_auth_api as api


@pytest.fixture
def probe(monkeypatch, tmp_path):
    monkeypatch.setattr(workbuddy, "runtime_lease", lambda target_id: nullcontext())
    monkeypatch.setattr(workbuddy, "command_argv", lambda target_id, **_: ["codebuddy"])
    monkeypatch.setattr(workbuddy, "get_workspace_root", lambda: tmp_path)


@pytest.mark.parametrize(
    ("response", "ready"),
    [({"sessionId": "workbuddy-session"}, True),
     (AcpRemoteError("session/new", {"code": -32000, "message": "Sign-in required",
                                      "data": {"category": "auth"}}), False),
     (AcpRemoteError("session/new", {"code": -32000, "message": "sensitive text",
                                      "data": {"category": "other"}}), None),
     ({}, None)],
)
def test_workbuddy_checks_readiness_without_prompt(probe, monkeypatch, response, ready):
    calls = []

    class Client:
        def __init__(self, argv, *, cwd, **kwargs):
            assert argv == ["codebuddy", "--acp"]
            self.cwd = cwd

        def request(self, method, payload):
            calls.append(method)
            if method == "initialize":
                return {"protocolVersion": 1}
            assert method == "session/new"
            assert payload == {"cwd": self.cwd, "mcpServers": []}
            if isinstance(response, AcpRemoteError):
                raise response
            return response

        def close(self):
            calls.append("close")

    monkeypatch.setattr(workbuddy, "AcpClient", Client)
    status = workbuddy.read_workbuddy_cli_local_account()
    assert calls == ["initialize", "session/new", "close"]
    assert status["cliInstalled"] is True
    assert status["loggedIn"] is ready
    assert status["account"] is None
    assert bool(status["error"]) == (ready is None)
    assert "sensitive text" not in (status["error"] or "")


def test_workbuddy_reports_missing_cli_without_starting_it(probe, monkeypatch):
    def missing(target_id, **_):
        raise install_manager.HarnessExecutableNotFound(target_id)

    monkeypatch.setattr(workbuddy, "command_argv", missing)
    status = workbuddy.read_workbuddy_cli_local_account()
    assert status["cliInstalled"] is False
    assert status["loggedIn"] is None
    assert status["error"] is None


@pytest.mark.parametrize("managed", [True, False])
def test_workbuddy_launches_extensionless_npm_entrypoint(monkeypatch, tmp_path, managed):
    monkeypatch.setattr(install_manager, "get_workspace_root", lambda: tmp_path)
    target_id = workbuddy.TARGET_ID
    root = install_manager.install_root(target_id) if managed else tmp_path / "external"
    package = root / "node_modules" / "@tencent-ai" / "codebuddy-code"
    entry = package / "bin" / "codebuddy"
    entry.parent.mkdir(parents=True)
    entry.write_text("#!/usr/bin/env node\n", encoding="utf-8")
    (package / "package.json").write_text(
        '{"name":"@tencent-ai/codebuddy-code","bin":{"codebuddy":"./bin/codebuddy"}}',
        encoding="utf-8",
    )
    shim = root / "codebuddy.cmd"
    shim.touch()
    monkeypatch.setattr(install_manager, "node_executable", lambda: "node-runtime")
    monkeypatch.setattr(install_manager.shutil, "which", {"codebuddy": str(shim)}.get)
    assert install_manager.command_argv(target_id) == ["node-runtime", str(entry)]


def test_workbuddy_login_requires_local_desktop_but_no_provider_store(monkeypatch):
    domain = api.ProviderAuthApiDomain(core=SimpleNamespace())
    request = SimpleNamespace()
    monkeypatch.setattr(api, "is_local_desktop_request", lambda _: False)
    with pytest.raises(HTTPException) as error:
        domain.start_local_native_account_login(request, workbuddy.TARGET_ID)
    assert error.value.status_code == 403

    monkeypatch.setattr(api, "is_local_desktop_request", lambda _: True)
    monkeypatch.setattr(api, "start_workbuddy_cli_login", lambda: {"kind": "terminal"})
    assert domain.start_local_native_account_login(request, workbuddy.TARGET_ID) == {"kind": "terminal"}
