"""The Codex ACP adapter must discover and run with the same CLI as the Codex node."""
import json
import os
from types import SimpleNamespace

import pytest

from src.harness import acp_controls, acp_sessions, codex_executable, install_manager
from src.harness.acp_targets import TARGETS
from src.harness.adapters import acp_agent
from src.harness.contracts import HarnessContext
from src.harness.file_lock import HarnessBusyError, file_lease
from src.harness.process_manager import HarnessProcesses


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    monkeypatch.setattr(install_manager, "get_workspace_root", lambda: str(tmp_path))
    monkeypatch.setattr(acp_controls, "get_workspace_root", lambda: str(tmp_path))
    monkeypatch.delenv("CODEX_PATH", raising=False)
    monkeypatch.setenv("PATH", str(tmp_path))
    return tmp_path


def test_discovery_history_and_resident_use_same_path_cli(workspace, monkeypatch):
    cli = workspace / ("codex.exe" if os.name == "nt" else "codex")
    cli.touch(mode=0o755)
    launches = []

    class Client:
        def __init__(self, argv, *, env, on_close=None, **kwargs):
            assert argv == ["adapter"]
            launches.append(env["CODEX_PATH"])
            self.on_close = on_close

        def request(self, method, params):
            if method == "initialize":
                return {"protocolVersion": 1, "agentCapabilities": {}}
            assert method == "session/new"
            return {"sessionId": "test", "configOptions": [{
                "id": "model", "name": "Model", "type": "select", "currentValue": "new",
                "options": [{"value": "new", "name": "New from CLI"}],
            }]}

        def is_alive(self):
            return True

        def close(self):
            if self.on_close:
                self.on_close()

    for module in (acp_controls, acp_sessions, acp_agent):
        monkeypatch.setattr(module, "command_argv", lambda key: ["adapter"])
        monkeypatch.setattr(module, "AcpClient", Client)
    config = {"target": "codex_acp", "selections": {}}
    fields = acp_controls.discover(config)
    assert fields[0]["options"] == [{"value": "new", "label": "New from CLI"}]
    req = SimpleNamespace(acp_config=("codex_acp", {}), cwd=str(workspace), approval_mode="interactive", graph_id="g")
    acp_sessions._open_short_lived_client(req, on_update=lambda _: None).close()
    context = HarnessContext(str(workspace / "config.json"), str(workspace), {"acp_config": config})
    manager = HarnessProcesses()
    try:
        manager.execute("acp_agent", context)
        assert manager.peek_adapter(workspace).session_state.controls == fields
    finally:
        manager.close_all()
    assert len(launches) == 3
    assert all(os.path.samefile(path, cli) for path in launches)
    assert "CODEX_PATH" not in os.environ


def test_managed_cli_precedes_path_and_preserves_native_environment(workspace, monkeypatch):
    modules = install_manager.install_root("codex") / "node_modules"
    root = modules / "@openai/codex"
    (root / "bin").mkdir(parents=True)
    (root / "bin/codex.js").touch()
    (root / "package.json").write_text(json.dumps({
        "name": "@openai/codex", "bin": {"codex": "bin/codex.js"},
    }), encoding="utf-8")
    shim = modules / ".bin" / ("codex.cmd" if os.name == "nt" else "codex")
    shim.parent.mkdir()
    shim.touch(mode=0o755)
    monkeypatch.setattr(install_manager, "node_executable", lambda: str(workspace / "node"))
    monkeypatch.setattr(install_manager.shutil, "which", lambda name: str(workspace / name))
    expected = shim
    if os.name == "nt":
        monkeypatch.setattr(codex_executable.platform, "machine", lambda: "AMD64")
        dependency = modules / "@openai/codex-win32-x64"
        expected = dependency / "vendor/x86_64-pc-windows-msvc/bin/codex.exe"
        expected.parent.mkdir(parents=True)
        expected.touch()
        (dependency / "package.json").write_text("{}", encoding="utf-8")

    env = {"CODEX_HOME": "chosen-home", "CODEX_MANAGED_BY_BUN": "1"}
    TARGETS["codex_acp"].configure_env(env)
    assert env["CODEX_PATH"] == str(expected)
    assert env["CODEX_HOME"] == "chosen-home"
    if os.name == "nt":
        assert env["CODEX_MANAGED_PACKAGE_ROOT"] == str(root.resolve())
        assert env["CODEX_MANAGED_BY_NPM"] == "1"
        assert "CODEX_MANAGED_BY_BUN" not in env

    shim.unlink()
    with pytest.raises(RuntimeError, match="launcher is missing"):
        TARGETS["codex_acp"].configure_env({})


def test_only_adapter_installed_uses_its_own_dependency(workspace):
    env = {"CODEX_HOME": "chosen-home"}
    TARGETS["codex_acp"].configure_env(env)
    assert env == {"CODEX_HOME": "chosen-home"}
    with pytest.raises(ValueError, match="Cannot find a launchable"):
        codex_executable.resolve_executable("codex")


def test_user_override_and_other_targets_are_untouched(workspace, monkeypatch):
    monkeypatch.setattr("src.harness.acp_targets.resolve_command", lambda *_: pytest.fail("unexpected CLI lookup"))
    env = {"CODEX_PATH": "custom-cli"}
    TARGETS["codex_acp"].configure_env(env)
    assert env == {"CODEX_PATH": "custom-cli"}
    other = {}
    TARGETS["opencode"].configure_env(other)
    assert other == {}


def test_shared_cli_update_blocks_discovery_and_releases_partial_locks(workspace):
    root = install_manager.install_root("codex").parent
    with file_lease(root / "codex.lock", exclusive=True):
        with pytest.raises(HarnessBusyError):
            acp_controls.discover({"target": "codex_acp", "selections": {}})
        with file_lease(root / "codex_acp.lock", exclusive=True):
            pass
        with install_manager.runtime_lease("opencode"):
            pass
