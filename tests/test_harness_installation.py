from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from fastapi import HTTPException
import pytest
from starlette.requests import Request

from src.harness import install_manager as manager
from src.harness.node_runtime import NodeRuntime
from src.harness.registry import descriptor
from src.web_backend.harness_api import HarnessApiDomain, HarnessOperation


def package(tmp_path, monkeypatch):
    monkeypatch.setattr(manager, "get_workspace_root", lambda: str(tmp_path))
    root = manager.install_root("pi") / "node_modules" / descriptor("pi").package
    root.mkdir(parents=True)
    (root / "cli.js").write_text("", encoding="utf-8")
    (root / "package.json").write_text(json.dumps({"name": descriptor("pi").package, "bin": {"pi": "cli.js"}}))
    return root


def test_installation_uses_declared_bin_and_rejects_escape(tmp_path, monkeypatch):
    root = package(tmp_path, monkeypatch)
    monkeypatch.setattr(manager, "node_executable", lambda: "/node")
    assert manager.managed_argv("pi") == ["/node", str((root / "cli.js").resolve())]
    (root / "package.json").write_text(json.dumps({"name": descriptor("pi").package, "bin": {"pi": "../../other.js"}}))
    with pytest.raises(ValueError, match="Invalid Harness executable"):
        manager.managed_argv("pi")


def test_external_installation_is_not_uninstalled(tmp_path, monkeypatch):
    monkeypatch.setattr(manager, "get_workspace_root", lambda: str(tmp_path))
    with pytest.raises(ValueError, match="Only installations owned"):
        manager.mutate_installation("pi", "uninstall")
    assert "pi" not in manager._MUTATING


def test_active_node_blocks_uninstall_and_releases_after_failure():
    with pytest.raises(RuntimeError, match="turn failed"):
        with manager.runtime_lease("pi"):
            with pytest.raises(RuntimeError, match="busy"):
                manager.mutate_installation("pi", "uninstall")
            raise RuntimeError("turn failed")
    assert manager._ACTIVE["pi"] == 0


def _fake_system_runtime() -> NodeRuntime:
    return NodeRuntime(Path("/node"), ("node", "npm-cli.js"), Path("/"), "24.0.0", "system")


def test_mutation_uses_fixed_package_and_workspace_prefix(tmp_path, monkeypatch):
    monkeypatch.setattr(manager, "get_workspace_root", lambda: str(tmp_path))
    monkeypatch.setattr(manager, "resolve_node_runtime", lambda **kwargs: (_fake_system_runtime(), ""))
    monkeypatch.setattr(manager, "find_node_runtime", lambda: _fake_system_runtime())
    called = []
    monkeypatch.setattr(manager, "run_process", lambda argv, **kwargs: called.append(argv) or "installed")
    monkeypatch.setattr(manager, "_inspect_installation", lambda key, **kwargs: {"status": "ready"})
    manager.mutate_installation("pi", "install")
    assert called[0][-1] == "@earendil-works/pi-coding-agent@latest"
    assert "--engine-strict" in called[0]
    assert "--install-strategy=nested" not in called[0]
    assert str(manager.install_root("pi")) in called[0]
    with pytest.raises(ValueError, match="Unknown Harness"):
        manager.mutate_installation("../../bad", "install")


def _write_ark_package(prefix: Path, version: str) -> Path:
    spec = descriptor("ark_cli")
    package_root = prefix / "node_modules" / spec.package
    package_root.mkdir(parents=True)
    (package_root / "package.json").write_text(json.dumps({
        "name": spec.package, "version": version, "bin": {spec.executable: "run.js"},
    }), encoding="utf-8")
    launcher = package_root / "run.js"
    launcher.touch()
    return launcher


@pytest.fixture
def managed_ark(tmp_path, monkeypatch):
    monkeypatch.setattr(manager, "get_workspace_root", lambda: str(tmp_path))
    monkeypatch.setattr(manager, "resolve_node_runtime", lambda **kwargs: (_fake_system_runtime(), ""))
    monkeypatch.setattr(manager, "find_node_runtime", lambda: _fake_system_runtime())
    monkeypatch.setattr(manager, "node_executable", lambda: "/node")
    return manager.install_root("ark_cli")


@pytest.mark.parametrize("action,existing,target", [
    ("install", False, "latest"), ("install", True, "latest"), ("upgrade", True, "1.1.0"),
])
def test_managed_ark_installs_fresh_nested_optional_dependencies(managed_ark, monkeypatch, action, existing, target):
    root = managed_ark
    spec = descriptor("ark_cli")
    relative_launcher = Path("node_modules") / spec.package / "run.js"
    old_lock = root / "package-lock.json"
    if existing:
        _write_ark_package(root, "1.0.0")
        old_lock.touch()
    monkeypatch.setattr(manager, "latest_version", lambda package, cwd, **kwargs: "1.1.0")
    probes = []
    staged = None

    def run(argv, *, cwd, timeout):
        nonlocal staged
        if argv[-1] == "--version":
            launcher = Path(argv[-2])
            probes.append(launcher)
            if staged is None or launcher == staged / relative_launcher:
                assert old_lock.exists() == existing
            else:
                assert not old_lock.exists()
            return "arkcli version 1.0.0" if staged is None else "arkcli version 1.1.0"
        staged = Path(cwd)
        assert staged != root and staged.parent == root.parent
        assert not list(staged.iterdir())
        assert argv[2] == "install"
        assert argv[argv.index("--prefix") + 1] == str(staged)
        assert "--global=false" in argv
        assert "--install-strategy=nested" in argv
        assert "--include=optional" in argv
        assert argv[-1] == f"{spec.package}@{target}"
        _write_ark_package(staged, "1.1.0")
        return "installed"

    monkeypatch.setattr(manager, "run_process", run)
    result = manager.mutate_installation("ark_cli", action)
    assert result["harness"]["status"] == "ready"
    assert result["harness"]["version"] == "arkcli version 1.1.0"
    assert probes[-2:] == [staged / relative_launcher, root / relative_launcher]
    assert sorted(path.name for path in root.parent.iterdir()) == ["ark_cli", "ark_cli.lock"]


@pytest.mark.parametrize("failure", ["npm", "probe", "rename"])
def test_managed_ark_reinstall_preserves_existing_package_on_failure(managed_ark, monkeypatch, failure):
    root = managed_ark
    launcher = _write_ark_package(root, "1.0.0")
    original = (launcher.parent / "package.json").read_bytes()

    def run(argv, *, cwd, timeout):
        if argv[-1] == "--version":
            if failure == "probe":
                raise RuntimeError("platform binary unavailable")
            return "arkcli version 1.1.0"
        _write_ark_package(Path(cwd), "1.1.0")
        if failure == "npm":
            raise RuntimeError("npm failed")
        return "installed"

    monkeypatch.setattr(manager, "run_process", run)
    if failure == "rename":
        rename = Path.rename

        def deny_promotion(path, target):
            if target == root and not path.name.endswith(".previous"):
                raise OSError("cannot promote candidate")
            return rename(path, target)

        monkeypatch.setattr(Path, "rename", deny_promotion)
    errors = {"npm": "npm failed", "probe": "Installation verification failed: platform binary unavailable",
              "rename": "cannot promote candidate"}
    with pytest.raises((RuntimeError, OSError), match=errors[failure]):
        manager.mutate_installation("ark_cli", "install")
    assert (launcher.parent / "package.json").read_bytes() == original
    assert sorted(path.name for path in root.parent.iterdir()) == ["ark_cli", "ark_cli.lock"]


def test_management_requires_owner_and_payload_is_closed():
    domain = HarnessApiDomain(SimpleNamespace())
    remote = Request({"type": "http", "client": ("203.0.113.8", 80), "headers": []})
    with pytest.raises(HTTPException) as error:
        domain.list_harnesses(remote)
    assert error.value.status_code == 403
    with pytest.raises(ValueError):
        HarnessOperation(action="install", command="arbitrary command")


def test_shared_runtime_locks_allow_concurrency_and_block_mutation(tmp_path):
    from src.harness.file_lock import file_lease
    path = tmp_path / "runtime.lock"
    with file_lease(path, exclusive=False):
        with file_lease(path, exclusive=False):
            with pytest.raises(RuntimeError, match="busy"):
                with file_lease(path, exclusive=True):
                    pytest.fail("exclusive lock must not succeed")
    with file_lease(path, exclusive=True):
        with pytest.raises(RuntimeError, match="busy"):
            with file_lease(path, exclusive=False):
                pytest.fail("shared lock must not succeed")
