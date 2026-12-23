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

from src.runtime_cancellation import CancellationRequested
from src.workspace_settings import get_workspace_root
from .process import run_process
from .external_executable import find_external_executable
from .file_lock import HarnessBusyError, file_lease
from .registry import AGENTPARK_ACP, UNMANAGED_INSTALLATIONS, descriptor, require_installable
from .node_runtime import (NodeRuntime, NodeRuntimeSecurityError, can_auto_install_node,
                           find_node_runtime, node_executable, resolve_node_runtime)
from .installation import (NpmInstallation, close_persistent_native_clients,
                           empty_installation_status, external_npm_installation,
                           package_entry, upgrade_installation)
from .node_engine_range import extract_required_node_engine, node_version_satisfies
from .updates import check_updates, installed_version, latest_version, version_key

_LOCK = threading.RLock()
_ACTIVE: dict[str, int] = {}
_MUTATING: set[str] = set()


class HarnessExecutableNotFound(RuntimeError):
    """No managed installation or PATH executable was found."""


class _PreflightFailure(Exception):
    """Wraps a failure raised before package files are mutated so processes can be restored."""

    def __init__(self, cause: BaseException):
        super().__init__(str(cause))
        self.cause = cause


def install_root(harness_id: str) -> Path:
    descriptor(harness_id)
    return Path(get_workspace_root()) / ".runtime" / "harnesses" / harness_id


def managed_argv(harness_id: str, *, runtime: NodeRuntime | None = None) -> list[str] | None:
    return _managed_argv(harness_id, install_root(harness_id), runtime=runtime)


def _managed_argv(harness_id: str, root: Path, *, runtime: NodeRuntime | None = None) -> list[str] | None:
    spec = descriptor(harness_id)
    if spec.installation != "npm" or not spec.package:
        return None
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
    return _npm_entry_argv(harness_id, target, runtime=runtime)


def _npm_entry_argv(harness_id: str, target: Path, *, runtime: NodeRuntime | None = None) -> list[str]:
    uses_node = target.suffix.lower() in {".js", ".mjs", ".cjs"}
    if not target.suffix:
        with target.open("rb") as handle:
            uses_node = handle.readline(128).rstrip(b"\r\n") == b"#!/usr/bin/env node"
    if uses_node:
        node = str(runtime.node) if runtime is not None else node_executable()
        flags = ["--stack-size=8192"] if harness_id == "openclaw" and os.name == "nt" else []
        return [node, *flags, str(target)]
    return [str(target)]


def _probe_version(
    argv: list[str], *, runtime: NodeRuntime | None = None, use_node_runtime: bool = True
) -> str:
    active = runtime if runtime is not None else (find_node_runtime() if use_node_runtime else None)
    env = active.process_env() if active is not None else None
    kwargs = {"env": env} if env is not None else {}
    version = run_process([*argv, "--version"], cwd=get_workspace_root(), timeout=20, **kwargs).strip()
    if not version:
        raise ValueError("Harness --version returned no version.")
    return version


def _require_external_executable(spec) -> str:
    executable = find_external_executable(spec.executable)
    if not executable:
        raise HarnessExecutableNotFound(f"{spec.name} is not installed.")
    return executable


def resolve_command(harness_id: str, command: str = "") -> str:
    """Existing SDK/app-server consumers accept an executable, not argv."""
    spec = descriptor(harness_id)
    if spec.installation == "external":
        if command and command != spec.executable:
            raise ValueError(f"{spec.name} does not accept an arbitrary command override: {command!r}")
        return _require_external_executable(spec)
    if command and command != spec.executable:
        return command
    if managed_argv(harness_id):
        root = install_root(harness_id) / "node_modules" / ".bin"
        path = root / (spec.executable + (".cmd" if os.name == "nt" else ""))
        if not path.is_file():
            raise RuntimeError(f"Managed Harness launcher is missing: {path}")
        return str(path)
    return spec.executable


def command_argv(harness_id: str, *, runtime: NodeRuntime | None = None) -> list[str]:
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
    if spec.installation == "external":
        return [_require_external_executable(spec)]
    managed = managed_argv(harness_id, runtime=runtime)
    if managed:
        return managed
    executable = shutil.which(spec.executable)
    if not executable:
        raise HarnessExecutableNotFound(f"{spec.name} is not installed.")
    if Path(executable).suffix.lower() in {".cmd", ".bat", ".ps1"}:
        target = package_entry(harness_id, external_npm_installation(harness_id, executable))
        return _npm_entry_argv(harness_id, target, runtime=runtime)
    return [executable]


def check_installation(harness_id: str, *, include_updates: bool = False) -> dict:
    _, _, result = empty_installation_status(harness_id)
    try:
        with runtime_lease(harness_id):
            return _inspect_installation(harness_id, include_updates=include_updates)
    except HarnessBusyError as exc:
        return {**result, "status": "busy", "error": str(exc)}
    except OSError as exc:
        return {**result, "status": "error", "error": str(exc)}


def _inspect_installation(harness_id: str, *, include_updates: bool = False) -> dict:
    """Inspect while the caller owns a shared runtime or exclusive update lease."""
    spec, flags, result = empty_installation_status(harness_id)
    try:
        if spec.installation == "builtin":
            return {**result, "status": "ready", "source": "builtin",
                    "executable_path": command_argv(harness_id)[0]}
        if spec.installation == "antigravity-native":
            from .antigravity_installation import check
            return {**asdict(spec), **flags, "needs_node_runtime": False,
                    **check(install_root(harness_id), include_updates=include_updates)}
        if spec.installation == "hermes-python":
            from .hermes_installation import check
            return {**asdict(spec), **flags, "needs_node_runtime": False,
                    **check(install_root(harness_id), include_updates=include_updates)}
        if spec.installation == "external":
            executable = find_external_executable(spec.executable)
            if not executable:
                return result
            return {**result, "status": "ready", "source": "external", "executable_path": executable,
                    "version": _probe_version([executable], use_node_runtime=False)[:300]}
        try:
            active_runtime = find_node_runtime()
        except CancellationRequested:
            raise
        except NodeRuntimeSecurityError as exc:
            return {**result, "status": "error", "error": str(exc), "needs_node_runtime": False}
        except (OSError, ValueError, RuntimeError, TimeoutError):
            active_runtime = None
        result["needs_node_runtime"] = active_runtime is None and can_auto_install_node()
        managed = (install_root(harness_id) / "node_modules" / spec.package / "package.json").exists()
        external = shutil.which(spec.executable)
        if not managed and not external:
            return result
        result.update(source="managed" if managed else "external", can_uninstall=managed)
        update_root = install_root(harness_id)
        try:
            installation = upgrade_installation(harness_id, update_root)
            update_root = installation.package_base
            result["package"] = installation.package
            result["can_upgrade"] = True
        except (OSError, ValueError, RuntimeError) as exc:
            result["upgrade_error"] = str(exc)
        argv = command_argv(harness_id, runtime=active_runtime) if active_runtime is not None else command_argv(harness_id)
        result["executable_path"] = argv[-1]
        version = _probe_version(argv, runtime=active_runtime)
        result.update(status="ready", version=version[:300])
        if harness_id == "claude":
            from .claude_sdk import is_sdk_available
            if not is_sdk_available(install_root(harness_id)):
                result.update(
                    status="error",
                    error="Claude Agent SDK is not installed. Click Install in Settings -> Harness to install it.",
                )
        if include_updates and result["can_upgrade"]:
            result.update(check_updates(harness_id, update_root, result, cwd=get_workspace_root(), runtime=active_runtime))
        elif include_updates:
            result.update(update_status="error", update_error=result["upgrade_error"])
    except CancellationRequested:
        raise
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
    if descriptor(harness_id).installation in UNMANAGED_INSTALLATIONS:
        # Built-in and externally managed runtimes have no AgentPark-owned installation files.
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
    if action not in {"install", "upgrade", "uninstall", "prepare_runtime"}:
        raise ValueError(f"Unknown Harness operation: {action}")
    spec = descriptor(harness_id)
    if action == "prepare_runtime":
        if spec.installation != "npm":
            raise ValueError(f"{spec.name} does not use a Node.js runtime.")
        runtime, note = resolve_node_runtime(auto_install=True)
        status = check_installation(harness_id, include_updates=True)
        output = note or f"Node.js v{runtime.version} ({runtime.source}) is ready."
        return {"harness": status, "output": output[-12000:], "restore_errors": [], "restored_count": 0}
    from .process_manager import HarnessProcesses
    manager = HarnessProcesses.instance()
    with _LOCK:
        if harness_id in _MUTATING:
            raise RuntimeError(f"Harness {harness_id} installation is being changed.")
        _MUTATING.add(harness_id)
    restore_paths: list[str] = []
    pre_mutation_error: BaseException | None = None
    entered_lease = False
    try:
        restore_paths = manager.suspend_type(harness_id)
        with file_lease(install_root(harness_id).parent / f"{harness_id}.lock", exclusive=True):
            entered_lease = True
            output = _mutate_installation(harness_id, action)
            status = _inspect_installation(harness_id)
            if action in {"install", "upgrade"} and status["status"] != "ready":
                raise RuntimeError(f"Installation verification failed: {status['error'] or status['status']}")
    except (HarnessBusyError, OSError) as exc:
        if entered_lease:
            raise
        pre_mutation_error = exc
    except _PreflightFailure as exc:
        pre_mutation_error = exc.cause
    finally:
        with _LOCK:
            _MUTATING.remove(harness_id)
    if pre_mutation_error is not None:
        restore_failures = manager.restore(restore_paths) if restore_paths else []
        if restore_failures:
            setattr(pre_mutation_error, "restore_errors", restore_failures)
        raise pre_mutation_error from None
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
    try:
        if action == "upgrade":
            installation = upgrade_installation(harness_id, root)
        if action == "uninstall" and not (root / "node_modules" / spec.package / "package.json").exists():
            raise ValueError("Only installations owned by AgentPark can be uninstalled here.")
        runtime, node_note = resolve_node_runtime(auto_install=(action in {"install", "upgrade"}))
        if action == "upgrade":
            argv = command_argv(harness_id, runtime=runtime) if runtime is not None else command_argv(harness_id)
            version = _probe_version(argv, runtime=runtime)
            current = installed_version(harness_id, installation.package_base, version,
                                        package=installation.package)
            target = latest_version(installation.package, str(installation.prefix), runtime=runtime)
            if version_key(target) <= version_key(current):
                raise ValueError(f"No newer release is available (installed {current}, latest {target}).")
    except Exception as exc:
        raise _PreflightFailure(exc) from exc
    if harness_id == "ark_cli" and action != "uninstall" and installation.prefix == root:
        output = _install_managed_ark(installation, action, target, runtime=runtime)
        return f"{node_note}\n{output}".strip() if node_note else output
    close_persistent_native_clients(harness_id)
    output = _run_npm_mutation(harness_id, installation, action, target, runtime=runtime)
    if node_note:
        output = f"{node_note}\n{output}".strip()
    if harness_id == "claude":
        from .claude_sdk import install_sdk, uninstall_sdk
        if action in {"install", "upgrade"}:
            output = f"{output}\n{install_sdk(root)}".strip()
        elif action == "uninstall":
            uninstall_sdk(root)
    return output


def _run_npm_mutation(harness_id: str, installation: NpmInstallation, action: str, target: str,
                      *, install_args: tuple[str, ...] = (), runtime: NodeRuntime | None = None) -> str:
    installation.prefix.mkdir(parents=True, exist_ok=True)
    active = runtime if runtime is not None else resolve_node_runtime(auto_install=False)[0]
    args = [*active.npm_argv, "uninstall" if action == "uninstall" else "install",
            *installation.scope_args(), "--no-audit", "--no-fund"]
    if action in {"install", "upgrade"}:
        args += ["--save-exact", "--engine-strict", *install_args, installation.package + "@" + target]
    else:
        args += [installation.package]
    env = active.process_env()
    kwargs = {"env": env} if env is not None else {}
    try:
        output = run_process(args, cwd=str(installation.prefix), timeout=900, **kwargs)
    except RuntimeError as exc:
        required_node = extract_required_node_engine(str(exc)) if action in {"install", "upgrade"} else ""
        if not required_node or node_version_satisfies(active.version, required_node):
            raise
        upgraded_runtime, upgraded_note = resolve_node_runtime(
            auto_install=True, node_engine_range=required_node,
        )
        retry_args = [
            *upgraded_runtime.npm_argv, "install",
            *installation.scope_args(), "--no-audit", "--no-fund",
            "--save-exact", "--engine-strict", *install_args, installation.package + "@" + target,
        ]
        retry_env = upgraded_runtime.process_env()
        retry_kwargs = {"env": retry_env} if retry_env is not None else {}
        retry_output = run_process(retry_args, cwd=str(installation.prefix), timeout=900, **retry_kwargs)
        output = f"{upgraded_note}\n{retry_output}".strip() if upgraded_note else retry_output
    if action == "upgrade":
        actual = installed_version(harness_id, installation.package_base, "", package=installation.package)
        if actual != target:
            raise RuntimeError(f"Upgrade verification failed: expected {target}, found {actual}.")
    return output


def _install_managed_ark(installation: NpmInstallation, action: str, target: str,
                         *, runtime: NodeRuntime | None = None) -> str:
    root = installation.prefix
    with tempfile.TemporaryDirectory(prefix=f".{root.name}-", dir=root.parent) as temporary:
        staged = Path(temporary)
        candidate = NpmInstallation(staged, staged, False, installation.package)
        output = _run_npm_mutation("ark_cli", candidate, action, target,
                                   install_args=("--install-strategy=nested", "--include=optional"),
                                   runtime=runtime)
        try:
            argv = _managed_argv("ark_cli", staged, runtime=runtime)
            if argv is None:
                raise ValueError("Managed Ark CLI package manifest is missing.")
            _probe_version(argv, runtime=runtime)
        except CancellationRequested:
            raise
        except (OSError, ValueError, RuntimeError, TimeoutError) as exc:
            raise RuntimeError(f"Installation verification failed: {exc}") from exc

        # Keep previous tree outside temp dir so rollback failure cannot delete it.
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
