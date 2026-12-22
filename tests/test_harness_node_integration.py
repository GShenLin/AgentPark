"""Integration tests for managed Node.js wiring across Harness install, upgrade, shells, and auth."""
from __future__ import annotations

from contextlib import nullcontext as _null_lease
import json
import os
from pathlib import Path
import shlex

import pytest

from nodes.claude_node.runtime import cli_path as claude_cli_path
from src.harness import install_manager as manager
from src.harness import node_dist
from src.harness import node_runtime
from src.harness import updates
from src.harness.file_lock import HarnessBusyError, file_lease
from src.harness.installation import external_npm_installation
from src.harness.jobs import HarnessJobs
from src.harness.plugins import dsh_catalog
from src.harness.registry import descriptor
from src.harness.terminal_launch import interactive_launch_spec, launch_harness_terminal
from src.provider_auth import ark_cli, doubao_cli_auth, native_local_accounts, workbuddy_cli_auth
from src.runtime_cancellation import CancellationRequested
from tests.test_harness_node_runtime import _FakeTransport, make_fake_dist_routes


def _write_pkg(base: Path, harness_id: str, version: str = "1.0.0") -> Path:
    spec = descriptor(harness_id)
    pkg = base / "node_modules" / spec.package
    pkg.mkdir(parents=True, exist_ok=True)
    entry = pkg / "cli.js"
    entry.write_text("", encoding="utf-8")
    (pkg / "package.json").write_text(
        json.dumps({"name": spec.package, "version": version, "bin": {spec.executable: "cli.js"}}),
        encoding="utf-8",
    )
    return entry


def test_old_system_node_triggers_managed_lts_and_wires_npm_and_probe(tmp_path, monkeypatch):
    spec = node_dist.current_node_platform()
    transport = _FakeTransport(make_fake_dist_routes("26.15.1", spec))
    monkeypatch.setattr(node_runtime, "get_workspace_root", lambda: str(tmp_path))
    monkeypatch.setattr(manager, "get_workspace_root", lambda: str(tmp_path))

    old_node = tmp_path / "sys" / ("node.exe" if spec.windows else "node")
    old_npm = tmp_path / "sys" / ("npm.cmd" if spec.windows else "npm")
    old_node.parent.mkdir(parents=True)
    old_node.write_bytes(b"old-node")
    old_npm.write_bytes(b"old-npm")
    monkeypatch.setattr(
        node_runtime.shutil, "which",
        lambda name: str(old_node) if name == "node" else (str(old_npm) if name == "npm" else None),
    )

    def fake_probe(argv, *, cwd, timeout, env=None):
        if Path(argv[0]).resolve() == old_node.resolve():
            return "v20.11.0\n"
        if len(argv) == 2 and argv[1] == "--version":
            return "v26.15.1\n"
        return "11.21.3\n"

    monkeypatch.setattr(node_runtime, "run_process", fake_probe)
    with pytest.raises(RuntimeError, match="v20.11.0"):
        node_runtime.npm_argv()
    assert transport.requested == []

    orig_ensure = node_runtime.ensure_managed_runtime
    monkeypatch.setattr(
        node_runtime, "ensure_managed_runtime",
        lambda root=None, **kw: orig_ensure(root, transport=transport),
    )
    dsh_root = manager.install_root("deepseek_harness")
    recorded: list[tuple[list[str], dict | None]] = []

    def fake_manager_run(argv, *, cwd, timeout, env=None):
        recorded.append((argv, env))
        if argv[-1] == "--version":
            return "0.2.5\n"
        _write_pkg(dsh_root, "deepseek_harness", "0.2.5")
        return "added 1 package"

    monkeypatch.setattr(manager, "run_process", fake_manager_run)
    result = manager.mutate_installation("deepseek_harness", "install")
    assert result["harness"]["status"] == "ready"
    assert result["harness"]["version"] == "0.2.5"
    assert "Installed workspace-managed Node.js v26.15.1" in result["output"]

    managed_rt = node_runtime.managed_runtime()
    assert managed_rt is not None
    assert len(recorded) == 2
    install_argv, install_env = recorded[0]
    probe_argv, probe_env = recorded[1]
    assert install_argv[: len(managed_rt.npm_argv)] == list(managed_rt.npm_argv)
    assert Path(probe_argv[0]).resolve() == managed_rt.node.resolve()
    for env in (install_env, probe_env):
        assert env is not None
        path_val = env.get("PATH") or env.get("Path") or ""
        assert path_val.split(os.pathsep)[0] == str(managed_rt.bin_dir)


def test_external_npm_harness_prepare_runtime_preserves_prefix_without_workspace_copy(tmp_path, monkeypatch):
    spec = node_dist.current_node_platform()
    transport = _FakeTransport(make_fake_dist_routes("26.15.1", spec))
    ws = tmp_path / "workspace"
    ws.mkdir()
    external = tmp_path / "external_prefix"
    if spec.windows:
        _write_pkg(external, "pi", "1.0.0")
        launcher = external / "pi.cmd"
        launcher.touch()
    else:
        entry = _write_pkg(external / "lib", "pi", "1.0.0")
        launcher = external / "bin" / "pi"
        launcher.parent.mkdir(parents=True)
        os.symlink(entry, launcher)

    monkeypatch.setattr(node_runtime, "get_workspace_root", lambda: str(ws))
    monkeypatch.setattr(manager, "get_workspace_root", lambda: str(ws))
    monkeypatch.setattr(node_runtime.shutil, "which", lambda _name: None)
    monkeypatch.setattr(manager.shutil, "which", lambda name: str(launcher) if name == "pi" else None)

    # Read-only check must NOT download, yet still identifies external upgradeability and needs_node_runtime.
    checked = manager.check_installation("pi", include_updates=True)
    assert transport.requested == []
    assert checked["source"] == "external"
    assert checked["can_upgrade"] is True
    assert checked["needs_node_runtime"] is True

    # prepare_runtime installs managed Node.js, does NOT suspend running processes, and creates NO managed copy.
    suspend_calls: list[str] = []
    from src.harness.process_manager import HarnessProcesses
    monkeypatch.setattr(HarnessProcesses.instance(), "suspend_type", lambda h: suspend_calls.append(h) or [])
    orig_ensure = node_runtime.ensure_managed_runtime
    monkeypatch.setattr(
        node_runtime, "ensure_managed_runtime",
        lambda root=None, **kw: orig_ensure(root, transport=transport),
    )
    monkeypatch.setattr(
        node_runtime, "run_process",
        lambda argv, **kw: "v26.15.1\n" if len(argv) == 2 and argv[1] == "--version" else "11.21.3\n",
    )
    monkeypatch.setattr(manager, "run_process", lambda argv, **kw: "1.0.0\n")
    monkeypatch.setattr(updates, "run_process", lambda argv, **kw: '"1.2.0"')

    prepared = manager.mutate_installation("pi", "prepare_runtime")
    assert suspend_calls == []
    assert "Installed workspace-managed Node.js v26.15.1" in prepared["output"]
    assert prepared["harness"]["source"] == "external"
    assert prepared["harness"]["status"] == "ready"
    assert prepared["harness"]["needs_node_runtime"] is False
    assert prepared["harness"]["can_upgrade"] is True
    assert prepared["harness"]["update_status"] == "available"
    assert prepared["harness"]["latest_version"] == "1.2.0"
    assert not manager.install_root("pi").exists()

    # Non-npm prepare_runtime fails before suspending; preflight Node failure on install restores suspended processes.
    with pytest.raises(ValueError, match="does not use a Node.js runtime"):
        manager.mutate_installation("antigravity", "prepare_runtime")
    assert suspend_calls == []

    restored: list[list[str]] = []
    monkeypatch.setattr(HarnessProcesses.instance(), "suspend_type", lambda h: ["node_a"])
    monkeypatch.setattr(HarnessProcesses.instance(), "restore", lambda paths: restored.append(list(paths)) or [])
    monkeypatch.setattr(manager, "resolve_node_runtime", lambda **kw: (_ for _ in ()).throw(RuntimeError("network down")))
    with pytest.raises(RuntimeError, match="network down"):
        manager.mutate_installation("pi", "install")
    assert restored == [["node_a"]]

    # Shared lease contention restores suspended processes and propagates HarnessBusyError.
    restored.clear()
    lock_path = manager.install_root("pi").parent / "pi.lock"
    with file_lease(lock_path, exclusive=False):
        with pytest.raises(HarnessBusyError):
            manager.mutate_installation("pi", "install")
    assert restored == [["node_a"]]

    # Download failure + restore failure preserves restore_errors on the failed HarnessJob.
    monkeypatch.setattr(
        HarnessProcesses.instance(), "restore",
        lambda paths: [{"node_id": "node_a", "error": "cannot restart"}],
    )
    job = {"harness_id": "pi", "action": "install", "status": "running", "error": "", "output": ""}
    HarnessJobs()._run(job)
    assert job["status"] == "failed"
    assert "network down" in job["error"]
    assert job["restore_errors"] == [{"node_id": "node_a", "error": "cannot restart"}]

    # Actual package mutation failure after preflight must NOT restore suspended processes.
    restored.clear()
    fake_sys = node_runtime.NodeRuntime(Path("/node"), ("npm",), Path("/"), "24.0.0", "system")
    monkeypatch.setattr(manager, "resolve_node_runtime", lambda **kw: (fake_sys, ""))
    monkeypatch.setattr(HarnessProcesses.instance(), "restore", lambda paths: restored.append(list(paths)) or [])
    monkeypatch.setattr(manager, "run_process", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("npm EPERM")))
    with pytest.raises(RuntimeError, match="npm EPERM"):
        manager.mutate_installation("pi", "install")
    assert restored == []

    # CancellationRequested must propagate out of updates.check_updates without being converted to update_status=error.
    monkeypatch.setattr(updates, "latest_version", lambda *a, **kw: (_ for _ in ()).throw(CancellationRequested("stop")))
    with pytest.raises(CancellationRequested):
        updates.check_updates("pi", external, {"version": "1.0.0", "package": descriptor("pi").package}, cwd=str(ws))


def test_manual_posix_terminal_and_workbuddy_login_preserve_managed_path(tmp_path, monkeypatch):
    bin_dir = tmp_path / "my workspace" / ".runtime" / "node" / "versions" / "v26.15.1-linux-x64" / "bin"
    bin_dir.mkdir(parents=True)
    node_bin = bin_dir / "node"
    node_bin.write_bytes(b"fake")
    fake_rt = node_runtime.NodeRuntime(node_bin, (str(bin_dir / "npm"),), bin_dir, "26.15.1", "managed")
    monkeypatch.setattr(node_runtime, "find_node_runtime", lambda root=None: fake_rt)
    monkeypatch.setattr("src.harness.terminal_launch.find_node_runtime", lambda root=None: fake_rt)
    monkeypatch.setattr("src.harness.terminal_launch.command_argv", lambda hid, **_: [str(node_bin), "dsh.js"])
    monkeypatch.setattr("src.harness.terminal_launch._resolve_cwd", lambda _cwd: str(tmp_path.resolve()))
    monkeypatch.setattr("src.harness.terminal_launch.os.name", "posix")
    monkeypatch.setattr("src.harness.terminal_launch.sys.platform", "linux")
    monkeypatch.setattr("src.harness.terminal_launch._launch_linux_terminal", lambda *a, **kw: None)
    monkeypatch.setattr("src.harness.terminal_launch.runtime_lease", lambda _hid: _null_lease())

    manual = launch_harness_terminal("deepseek_harness")
    assert manual["kind"] == "manual"
    expected_prefix = f'PATH={shlex.quote(str(bin_dir))}:"$PATH" '
    assert expected_prefix in manual["command"]

    # Non-npm harnesses (e.g., Antigravity) must NEVER receive managed Node PATH even if Node lookup fails.
    monkeypatch.setattr("src.harness.terminal_launch.find_node_runtime", lambda root=None: (_ for _ in ()).throw(ValueError("broken node")))
    monkeypatch.setattr("src.harness.terminal_launch.command_argv", lambda hid, **_: ["/usr/local/bin/agy"])
    agy_manual = launch_harness_terminal("antigravity")
    assert agy_manual["kind"] == "manual"
    assert "PATH=" not in agy_manual["command"]

    monkeypatch.setattr("src.harness.terminal_launch.find_node_runtime", lambda root=None: fake_rt)
    monkeypatch.setattr("src.harness.terminal_launch.command_argv", lambda hid, **_: [str(node_bin), "dsh.js"])
    _, term_env = interactive_launch_spec("deepseek_harness")
    assert (term_env.get("PATH") or term_env.get("Path") or "").split(os.pathsep)[0] == str(bin_dir)

    # Non-Windows WorkBuddy login command must also carry managed PATH.
    monkeypatch.setattr(workbuddy_cli_auth, "_workspace", lambda: str(tmp_path.resolve()))
    monkeypatch.setattr(workbuddy_cli_auth, "runtime_lease", lambda _hid: _null_lease())
    monkeypatch.setattr(workbuddy_cli_auth, "find_node_runtime", lambda: fake_rt)
    monkeypatch.setattr(workbuddy_cli_auth.os, "name", "posix")
    monkeypatch.setattr(workbuddy_cli_auth, "command_argv", lambda _id, **_: [str(node_bin), "codebuddy"])
    login = workbuddy_cli_auth.start_workbuddy_cli_login()
    assert login["kind"] == "manual"
    assert expected_prefix in login["command"]


def test_claude_resolve_cli_path_supports_managed_windows_shim_and_posix(tmp_path, monkeypatch):
    # Windows workspace-managed .bin/claude.cmd layout
    root = tmp_path / "claude"
    pkg = root / "node_modules" / "@anthropic-ai" / "claude-code"
    (pkg / "bin").mkdir(parents=True)
    exe = pkg / "bin" / "claude.exe"
    exe.write_bytes(b"mz")
    (pkg / "package.json").write_text(
        json.dumps({"name": "@anthropic-ai/claude-code", "bin": {"claude": "bin/claude.exe"}}),
        encoding="utf-8",
    )
    shim = root / "node_modules" / ".bin" / "claude.cmd"
    shim.parent.mkdir(parents=True)
    shim.write_text("@echo off\n", encoding="utf-8")

    monkeypatch.setattr(claude_cli_path.shutil, "which", lambda _cmd: str(shim))
    assert Path(claude_cli_path.resolve_claude_cli_path(str(shim), windows=True)).resolve() == exe.resolve()

    # Tampered manifest name must fail strictly even if bin/claude.exe exists.
    (pkg / "package.json").write_text(
        json.dumps({"name": "wrong-package", "bin": {"claude": "bin/claude.exe"}}),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="Unexpected Harness package manifest"):
        claude_cli_path.resolve_claude_cli_path(str(shim), windows=True)

    # POSIX accepts executable without .exe suffix
    posix_bin = tmp_path / "claude_bin"
    posix_bin.write_text("#!/usr/bin/env node\n", encoding="utf-8")
    monkeypatch.setattr(claude_cli_path.shutil, "which", lambda _cmd: str(posix_bin))
    assert Path(claude_cli_path.resolve_claude_cli_path(str(posix_bin), windows=False)).resolve() == posix_bin.resolve()


def test_provider_auth_and_dsh_catalog_preserve_managed_errors_and_use_managed_node(tmp_path, monkeypatch):
    # ark_cli / doubao_cli / native_local_accounts must not swallow managed_argv errors.
    monkeypatch.setattr(ark_cli, "managed_argv", lambda _h: (_ for _ in ()).throw(RuntimeError("Node.js 22.12.0+ required")))
    monkeypatch.setattr(ark_cli.shutil, "which", lambda _n: "/external/arkcli")
    with pytest.raises(RuntimeError, match="Node.js 22.12.0"):
        ark_cli.arkcli_command_argv()
    ark_status = ark_cli.read_ark_local_account()
    assert ark_status["cliInstalled"] is False
    assert "Node.js 22.12.0" in (ark_status["error"] or "")

    monkeypatch.setattr(doubao_cli_auth, "managed_argv", lambda _h: (_ for _ in ()).throw(RuntimeError("Node.js 22.12.0+ required")))
    monkeypatch.setattr(doubao_cli_auth.shutil, "which", lambda _n: "/external/doubao")
    with pytest.raises(RuntimeError, match="Node.js 22.12.0"):
        doubao_cli_auth.doubao_cli_command_argv()
    doubao_status = doubao_cli_auth.read_doubao_cli_local_account()
    assert doubao_status["cliInstalled"] is False
    assert "Node.js 22.12.0" in (doubao_status["error"] or "")

    monkeypatch.setattr(native_local_accounts, "managed_argv", lambda _h: (_ for _ in ()).throw(RuntimeError("Node.js 22.12.0+ required")))
    monkeypatch.setattr(native_local_accounts.shutil, "which", lambda _n: "/external/dsh")
    installed, err = native_local_accounts._detect_cli_installed(("deepseek_harness", "dsh"))
    assert installed is False
    assert "Node.js 22.12.0" in (err or "")

    # External ark/doubao CLIs with corrupt managed Node report errors in their own status dict instead of crashing.
    monkeypatch.setattr(ark_cli, "managed_argv", lambda _h, **_: None)
    monkeypatch.setattr(ark_cli.shutil, "which", lambda _n: "/external/arkcli")
    monkeypatch.setattr(ark_cli, "find_node_runtime", lambda: (_ for _ in ()).throw(ValueError("corrupt managed node")))
    ark_ext = ark_cli.read_ark_local_account()
    assert "corrupt managed node" in (ark_ext["error"] or "")

    monkeypatch.setattr(doubao_cli_auth, "managed_argv", lambda _h, **_: None)
    monkeypatch.setattr(doubao_cli_auth.shutil, "which", lambda _n: "/external/doubao")
    monkeypatch.setattr(doubao_cli_auth, "find_node_runtime", lambda: (_ for _ in ()).throw(ValueError("corrupt managed node")))
    doubao_ext = doubao_cli_auth.read_doubao_cli_local_account()
    assert "corrupt managed node" in (doubao_ext["error"] or "")

    # Security error in check_installation must surface as error and never offer auto-install button.
    monkeypatch.setattr(manager, "get_workspace_root", lambda: str(tmp_path))
    monkeypatch.setattr(manager, "find_node_runtime", lambda: (_ for _ in ()).throw(node_runtime.NodeRuntimeSecurityError("redirected .runtime")))
    sec_status = manager.check_installation("pi")
    assert sec_status["status"] == "error"
    assert sec_status["needs_node_runtime"] is False
    assert "redirected .runtime" in sec_status["error"]

    # DSH catalog loader uses managed Node executable.
    node_bin = tmp_path / "managed_node"
    node_bin.write_bytes(b"node")
    fake_rt = node_runtime.NodeRuntime(node_bin, (str(node_bin), "npm-cli.js"), tmp_path, "26.15.1", "managed")
    monkeypatch.setattr(dsh_catalog, "find_node_runtime", lambda: fake_rt)
    seen_argv: list[list[str]] = []
    nm = tmp_path / "nm"
    mod = nm / "@deepseek-ai" / "dsh-official-bundles" / "lib" / "index.js"
    mod.parent.mkdir(parents=True)
    mod.write_text("", encoding="utf-8")
    monkeypatch.setattr(
        dsh_catalog, "run_plugin_command",
        lambda argv, **kw: (seen_argv.append(argv) or json.dumps({"optionalBundles": []}), ""),
    )
    data, warnings = dsh_catalog.load_official_bundles_metadata(nm, {})
    assert warnings == []
    assert data == {"optionalBundles": []}
    assert seen_argv[0][0] == str(node_bin)
