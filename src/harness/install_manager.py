"""Workspace installation management and in-place upgrades of detected npm installations."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import threading
from contextlib import ExitStack, contextmanager
from dataclasses import asdict

from src.workspace_settings import get_workspace_root
from .process import run_process
from .file_lock import HarnessBusyError, file_lease
from .registry import AGENTPARK_ACP, descriptor, require_installable
from .npm import npm_argv
from .installation import NpmInstallation, external_npm_installation, package_entry, upgrade_installation
from .updates import HarnessUpdate, check_updates, installed_version, latest_version, version_key

_LOCK = threading.RLock()
_ACTIVE: dict[str, int] = {}
_MUTATING: set[str] = set()


class HarnessExecutableNotFound(RuntimeError):
    """No managed installation or PATH executable was found."""


def install_root(harness_id: str) -> Path:
    descriptor(harness_id)
    return Path(get_workspace_root()) / ".runtime" / "harnesses" / harness_id


def managed_argv(harness_id: str) -> list[str] | None:
    return _managed_argv(harness_id, install_root(harness_id))


def _managed_argv(harness_id: str, root: Path) -> list[str] | None:
    spec = descriptor(harness_id)
    package_root = root / "node_modules" / spec.package
    manifest = package_root / "package.json"
    if not manifest.exists():
        return None
    data = json.loads(manifest.read_text(encoding="utf-8"))
    if data.get("name") != spec.package:
        raise ValueError(f"Unexpected package in managed Harness directory: {manifest}")
    binaries = data.get("bin")
    entry = binaries.get(spec.executable) if isinstance(binaries, dict) else binaries
    if not isinstance(entry, str) or not entry:
        raise ValueError(f"Package {spec.package} does not declare {spec.executable}.")
    target = (package_root / entry).resolve()
    if not target.is_relative_to(package_root.resolve()) or not target.is_file():
        raise ValueError(f"Invalid Harness executable: {target}")
    return _npm_entry_argv(harness_id, target)


def _npm_entry_argv(harness_id: str, target: Path) -> list[str]:
    uses_node = target.suffix.lower() in {".js", ".mjs", ".cjs"}
    if not target.suffix:
        with target.open("rb") as handle:
            uses_node = handle.readline(128).rstrip(b"\r\n") == b"#!/usr/bin/env node"
    if uses_node:
        node = shutil.which("node")
        if not node:
            raise RuntimeError("Node.js is required to run this Harness.")
        # Supply OpenClaw's required Windows stack size in the first process.
        # Otherwise its launcher starts a second Node process solely to add it.
        flags = ["--stack-size=8192"] if harness_id == "openclaw" and os.name == "nt" else []
        return [node, *flags, str(target)]
    return [str(target)]


def _probe_version(argv: list[str]) -> str:
    version = run_process([*argv, "--version"], cwd=get_workspace_root(), timeout=20).strip()
    if not version:
        raise ValueError("Harness --version returned no version.")
    return version


def resolve_command(harness_id: str, command: str = "") -> str:
    """Existing SDK/app-server consumers accept an executable, not argv."""
    spec = descriptor(harness_id)
    if command and command != spec.executable:
        return command
    if managed_argv(harness_id):
        root = install_root(harness_id) / "node_modules" / ".bin"
        path = root / (spec.executable + (".cmd" if os.name == "nt" else ""))
        if not path.is_file():
            raise RuntimeError(f"Managed Harness launcher is missing: {path}")
        return str(path)
    return spec.executable


def command_argv(harness_id: str) -> list[str]:
    spec = descriptor(harness_id)
    if spec == AGENTPARK_ACP:
        if getattr(sys, "frozen", False):
            command = [sys.executable, "acp"]
        else:
            script = Path(__file__).resolve().parents[2] / "scripts" / "agentpark_acp.py"
            command = [sys.executable, "-I", "-u", str(script)]
        return [*command, "--workspace-root", get_workspace_root()]
    if spec.installation == "antigravity-native":
        from .antigravity_installation import command
        return command(install_root(harness_id))
    if spec.installation == "hermes-python":
        from .hermes_installation import command
        return command(install_root(harness_id))
    managed = managed_argv(harness_id)
    if managed:
        return managed
    executable = shutil.which(spec.executable)
    if not executable:
        raise HarnessExecutableNotFound(f"{spec.name} is not installed.")
    if Path(executable).suffix.lower() in {".cmd", ".bat", ".ps1"}:
        target = package_entry(harness_id, external_npm_installation(harness_id, executable))
        return _npm_entry_argv(harness_id, target)
    return [executable]


def _capability_flags(harness_id: str) -> dict[str, bool]:
    from .plugins.registry import supports_plugins
    from .terminal_launch import supports_terminal_launch
    return {
        "can_launch_terminal": supports_terminal_launch(harness_id),
        "supports_plugins": supports_plugins(harness_id),
    }


def check_installation(harness_id: str, *, include_updates: bool = False) -> dict:
    spec = descriptor(harness_id)
    flags = _capability_flags(harness_id)
    result = {**asdict(spec), "status": "missing", "version": "", "source": "none",
              "executable_path": "", "error": "", "can_uninstall": False,
              "can_upgrade": False, "upgrade_error": "", **flags, **asdict(HarnessUpdate())}
    try:
        with runtime_lease(harness_id):
            return _inspect_installation(harness_id, include_updates=include_updates)
    except HarnessBusyError as exc:
        return {**result, "status": "busy", "error": str(exc)}
    except OSError as exc:
        return {**result, "status": "error", "error": str(exc)}


def _inspect_installation(harness_id: str, *, include_updates: bool = False) -> dict:
    """Inspect while the caller owns a shared runtime or exclusive update lease."""
    spec = descriptor(harness_id)
    flags = _capability_flags(harness_id)
    result = {**asdict(spec), "status": "missing", "version": "", "source": "none",
              "executable_path": "", "error": "", "can_uninstall": False,
              "can_upgrade": False, "upgrade_error": "", **flags, **asdict(HarnessUpdate())}
    try:
        if spec.installation == "builtin":
            return {**result, "status": "ready", "source": "builtin",
                    "executable_path": command_argv(harness_id)[0]}
        if spec.installation == "antigravity-native":
            from .antigravity_installation import check
            return {**asdict(spec), **flags, **check(install_root(harness_id), include_updates=include_updates)}
        if spec.installation == "hermes-python":
            from .hermes_installation import check
            return {**asdict(spec), **flags, **check(install_root(harness_id), include_updates=include_updates)}
        managed = (install_root(harness_id) / "node_modules" / spec.package / "package.json").exists()
        external = shutil.which(spec.executable)
        if not managed and not external:
            return result
        result.update(source="managed" if managed else "external", can_uninstall=managed)
        argv = command_argv(harness_id)
        result["executable_path"] = argv[-1]
        version = _probe_version(argv)
        result.update(status="ready", version=version[:300])
        if harness_id == "claude":
            from .claude_sdk import is_sdk_available
            if not is_sdk_available(install_root(harness_id)):
                result.update(
                    status="error",
                    error="Claude Agent SDK is not installed. Click Install in Settings -> Harness to install it.",
                )
        update_root = install_root(harness_id)
        try:
            installation = upgrade_installation(harness_id, update_root)
            update_root = installation.package_base
            result["package"] = installation.package
            result["can_upgrade"] = True
        except (OSError, ValueError, RuntimeError) as exc:
            result["upgrade_error"] = str(exc)
        if include_updates and result["can_upgrade"]:
            result.update(check_updates(harness_id, update_root, result, cwd=get_workspace_root()))
        elif include_updates:
            # Without a verified distribution, an upstream release is not
            # evidence of an update for this external executable.
            result.update(update_status="error", update_error=result["upgrade_error"])
    except (OSError, ValueError, RuntimeError, TimeoutError) as exc:
        result.update(status="error", error=str(exc))
    return result


def runtime_installations(harness_id: str) -> tuple[str, ...]:
    """The primary installation and any CLI whose updates affect this runtime."""
    if harness_id == "codex_acp":
        # Coordinate changes even when CODEX_PATH names the same binary or
        # installing the standalone CLI will replace the adapter's bundled one.
        return harness_id, "codex"
    return (harness_id,)


@contextmanager
def runtime_lease(harness_id: str):
    """Lease runtime files for this operation. Residents may retain them via pop_all()."""
    if descriptor(harness_id).installation == "builtin":
        # A built-in runtime has no installation files under the npm updater.
        with ExitStack() as leases:
            yield leases
        return
    installations = runtime_installations(harness_id)
    with _LOCK:
        for key in installations:
            if key in _MUTATING:
                raise HarnessBusyError(f"Harness {key} installation is being changed.")
        for key in installations:
            _ACTIVE[key] = _ACTIVE.get(key, 0) + 1
    try:
        with ExitStack() as leases:
            for key in installations:
                leases.enter_context(file_lease(install_root(key).parent / f"{key}.lock", exclusive=False))
            yield leases
    finally:
        with _LOCK:
            for key in installations:
                _ACTIVE[key] -= 1


def mutate_installation(harness_id: str, action: str) -> dict:
    require_installable(harness_id)
    if action not in {"install", "upgrade", "uninstall"}:
        raise ValueError(f"Unknown Harness operation: {action}")
    from .process_manager import HarnessProcesses
    manager = HarnessProcesses.instance()
    with _LOCK:
        if harness_id in _MUTATING:
            raise RuntimeError(f"Harness {harness_id} installation is being changed.")
        _MUTATING.add(harness_id)
    try:
        # Mark unavailable before cancelling turns, then wait for their shared
        # runtime leases to drain before acquiring the exclusive file lease.
        # This order prevents an updater waiting on a turn it still needs to stop.
        restore_paths = manager.suspend_type(harness_id)
        with file_lease(install_root(harness_id).parent / f"{harness_id}.lock", exclusive=True):
            output = _mutate_installation(harness_id, action)
            status = _inspect_installation(harness_id)
            if action in {"install", "upgrade"} and status["status"] != "ready":
                raise RuntimeError(f"Installation verification failed: {status['error'] or status['status']}")
    finally:
        with _LOCK:
            _MUTATING.remove(harness_id)
    failures = manager.restore(restore_paths) if action != "uninstall" else []
    if action == "uninstall":
        for path in restore_paths:
            manager.stop(path)
    return {"harness": status, "output": output[-12000:], "restore_errors": failures,
            "restored_count": sum(manager.status(path)["state"] == "ready" for path in restore_paths)}


def _mutate_installation(harness_id: str, action: str) -> str:
    spec = descriptor(harness_id)
    if action not in {"install", "upgrade", "uninstall"}:
        raise ValueError(f"Unknown Harness operation: {action}")
    if spec.installation == "antigravity-native":
        from .antigravity_installation import mutate
        return mutate(install_root(harness_id), action)
    if spec.installation == "hermes-python":
        from .hermes_installation import mutate
        return mutate(install_root(harness_id), action)
    root = install_root(harness_id)
    installation = NpmInstallation(root, root, False, spec.package)
    target = "latest"
    if action == "upgrade":
        installation = upgrade_installation(harness_id, root)
        # Recheck under the exclusive lease: another client may have updated since the UI check.
        version = _probe_version(command_argv(harness_id))
        current = installed_version(harness_id, installation.package_base, version,
                                    package=installation.package)
        target = latest_version(installation.package, str(installation.prefix))
        if version_key(target) <= version_key(current):
            raise ValueError(f"No newer release is available (installed {current}, latest {target}).")
    if harness_id == "ark_cli" and action != "uninstall" and installation.prefix == root:
        return _install_managed_ark(installation, action, target)
    # Persistent native clients must release executable handles before npm replaces files.
    if harness_id == "openclaw":
        from .openclaw_session import OpenClawSessions
        if OpenClawSessions._instance is not None:
            OpenClawSessions._instance.close_all()
    if harness_id == "codex":
        from nodes.codex_node.runtime.session_manager import CodexSessionManager
        if CodexSessionManager._instance is not None:
            CodexSessionManager._instance.close_all()
    if harness_id == "claude":
        from .claude_sdk import ensure_sdk_on_path
        if ensure_sdk_on_path():
            from nodes.claude_node.runtime.session_manager import ClaudeSessionManager
            if ClaudeSessionManager._instance is not None:
                ClaudeSessionManager._instance.close_all()
                ClaudeSessionManager._instance = None
    if action == "uninstall" and not (root / "node_modules" / spec.package / "package.json").exists():
        raise ValueError("Only installations owned by AgentPark can be uninstalled here.")
    output = _run_npm_mutation(harness_id, installation, action, target)
    if harness_id == "claude":
        from .claude_sdk import install_sdk, uninstall_sdk
        if action in {"install", "upgrade"}:
            sdk_output = install_sdk(root)
            output = f"{output}\n{sdk_output}".strip()
        elif action == "uninstall":
            uninstall_sdk(root)
    return output


def _run_npm_mutation(harness_id: str, installation: NpmInstallation, action: str, target: str,
                      *, install_args: tuple[str, ...] = ()) -> str:
    installation.prefix.mkdir(parents=True, exist_ok=True)
    args = [*npm_argv(), "uninstall" if action == "uninstall" else "install",
            *installation.scope_args(), "--no-audit", "--no-fund"]
    if action in {"install", "upgrade"}:
        args += ["--save-exact", "--engine-strict", *install_args, installation.package + "@" + target]
    else:
        args += [installation.package]
    output = run_process(args, cwd=str(installation.prefix), timeout=900)
    if action == "upgrade":
        actual = installed_version(harness_id, installation.package_base, "", package=installation.package)
        if actual != target:
            raise RuntimeError(f"Upgrade verification failed: expected {target}, found {actual}.")
    return output


def _install_managed_ark(installation: NpmInstallation, action: str, target: str) -> str:
    root = installation.prefix
    # Ark's launcher requires the optional native package inside its own node_modules.
    # npm can reuse a previously hoisted tree even after the strategy is changed.
    with tempfile.TemporaryDirectory(prefix=f".{root.name}-", dir=root.parent) as temporary:
        staged = Path(temporary)
        candidate = NpmInstallation(staged, staged, False, installation.package)
        output = _run_npm_mutation("ark_cli", candidate, action, target,
                                   install_args=("--install-strategy=nested", "--include=optional"))
        try:
            argv = _managed_argv("ark_cli", staged)
            if argv is None:
                raise ValueError("Managed Ark CLI package manifest is missing.")
            _probe_version(argv)
        except (OSError, ValueError, RuntimeError, TimeoutError) as exc:
            raise RuntimeError(f"Installation verification failed: {exc}") from exc

        # Keep the previous tree outside the temporary directory so that a failed
        # rollback cannot cause it to be removed by temporary-directory cleanup.
        previous = staged.with_name(staged.name + ".previous") if root.exists() else None
        if previous is not None:
            root.rename(previous)
        try:
            staged.rename(root)
        except OSError:
            if previous is not None:
                try:
                    previous.rename(root)
                except OSError as exc:
                    raise RuntimeError(f"Could not restore the previous Ark CLI installation: {previous}") from exc
            raise
        if previous is not None:
            shutil.rmtree(previous)
    return output
