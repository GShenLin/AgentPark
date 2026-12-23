"""Workspace-managed portable Node.js LTS resolution, installation, and PATH wiring."""
from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import tempfile
import threading
from typing import Literal
import uuid

from src.providers.curl_transport import CurlHttpTransport
from src.runtime_cancellation import CancellationRequested
from src.workspace_settings import get_workspace_root
from .file_lock import file_lease
from .node_dist import (
    current_node_platform,
    download_and_extract_lts,
    parse_node_version,
)
from .node_engine_range import node_version_satisfies
from .process import run_process

MIN_NODE_VERSION: tuple[int, int, int] = (22, 12, 0)
MIN_NODE_VERSION_TEXT = "22.12.0"

_GENERATION_DIR_RE = re.compile(r"^v[0-9]+\.[0-9]+\.[0-9]+-[a-z0-9-]+(?:-[0-9a-f]{8})?$")
_INSTALL_LOCK = threading.Lock()
_PROBE_CACHE_LOCK = threading.Lock()
_NODE_VERSION_CACHE: dict[tuple[str, int, int], str] = {}
_NPM_VERSION_CACHE: dict[tuple[str, int, int, str, int, int], str] = {}
_NODE_LOCK_TIMEOUT_SEC = 600.0


class NodeRuntimeSecurityError(ValueError):
    """Raised when managed Node.js paths escape or redirect outside the workspace."""


@dataclass(frozen=True)
class NodeRuntime:
    node: Path
    npm_argv: tuple[str, ...]
    bin_dir: Path
    version: str
    source: Literal["system", "managed"]

    def configure_env(self, env: dict[str, str]) -> dict[str, str]:
        if self.source == "managed":
            prepend_path(env, self.bin_dir)
        return env

    def process_env(self) -> dict[str, str] | None:
        return prepend_path(os.environ.copy(), self.bin_dir) if self.source == "managed" else None


def _is_redirect(path: Path) -> bool:
    if path.is_symlink():
        return True
    isjunction = getattr(os.path, "isjunction", None)
    return bool(isjunction and isjunction(path))


def _ensure_workspace_owned_path(target: Path, anchor: Path, label: str) -> None:
    """Walk every path segment from anchor to target, rejecting symlinks/junctions."""
    anchor_abs = Path(os.path.abspath(anchor))
    target_abs = Path(os.path.abspath(target))
    try:
        rel = target_abs.relative_to(anchor_abs)
    except ValueError as exc:
        raise NodeRuntimeSecurityError(f"{label} escapes owned root: {target}") from exc
    current = anchor_abs
    expected_resolved = anchor_abs.resolve()
    for part in rel.parts:
        current = current / part
        if _is_redirect(current):
            raise NodeRuntimeSecurityError(f"Refusing redirected {label} path: {current}")
        if current.exists():
            resolved = current.resolve()
            if resolved != expected_resolved / part:
                raise NodeRuntimeSecurityError(f"Refusing redirected {label} path: {current}")
            expected_resolved = resolved
        else:
            expected_resolved = expected_resolved / part


def _normalize_path_entry(entry: str) -> str:
    cleaned = os.path.abspath(entry)
    return os.path.normcase(cleaned) if os.name == "nt" else cleaned


def prepend_path(env: dict[str, str], directory: Path) -> dict[str, str]:
    """Prepend directory to PATH, merging and deduplicating Windows case variants."""
    if os.name == "nt":
        path_keys = [key for key in list(env) if key.casefold() == "path"]
        key = path_keys[0] if path_keys else "PATH"
        existing = [env.get(key, ""), *(env.pop(dup) for dup in path_keys[1:])]
    else:
        key = "PATH"
        existing = [env.get(key, "")]

    target = str(directory)
    seen: set[str] = {_normalize_path_entry(target)}
    merged: list[str] = [target]
    for raw in existing:
        for entry in (raw.split(os.pathsep) if raw else ()):
            if not entry:
                continue
            norm = _normalize_path_entry(entry)
            if norm not in seen:
                seen.add(norm)
                merged.append(entry)
    env[key] = os.pathsep.join(merged)
    return env


def probe_node_version(node_path: str | Path) -> str:
    candidate = Path(node_path)
    stat_result = candidate.stat()
    if stat_result.st_size == 0:
        raise ValueError(f"Node.js executable is empty: {candidate}")
    cache_key = (str(candidate.resolve()), stat_result.st_mtime_ns, stat_result.st_size)
    with _PROBE_CACHE_LOCK:
        cached = _NODE_VERSION_CACHE.get(cache_key)
    if cached is not None:
        return cached
    raw = run_process([str(candidate), "--version"], cwd=str(candidate.parent), timeout=15).strip()
    normalized = ".".join(str(part) for part in parse_node_version(raw))
    with _PROBE_CACHE_LOCK:
        _NODE_VERSION_CACHE[cache_key] = normalized
    return normalized


def _probe_npm_version(runtime: NodeRuntime) -> str:
    node_stat = runtime.node.stat()
    npm_target = Path(runtime.npm_argv[-1])
    npm_stat = npm_target.stat()
    if node_stat.st_size == 0 or npm_stat.st_size == 0:
        raise ValueError(f"Managed npm runtime file is empty: {npm_target}")
    cache_key = (
        str(runtime.node.resolve()), node_stat.st_mtime_ns, node_stat.st_size,
        str(npm_target.resolve()), npm_stat.st_mtime_ns, npm_stat.st_size,
    )
    with _PROBE_CACHE_LOCK:
        cached = _NPM_VERSION_CACHE.get(cache_key)
    if cached is not None:
        return cached
    env = prepend_path(os.environ.copy(), runtime.bin_dir)
    npm_version = run_process([*runtime.npm_argv, "--version"], cwd=str(runtime.bin_dir), env=env, timeout=30).strip()
    if not npm_version:
        raise RuntimeError("Managed npm --version returned no output.")
    with _PROBE_CACHE_LOCK:
        _NPM_VERSION_CACHE[cache_key] = npm_version
    return npm_version


def _npm_argv_for_paths(node: Path, npm: Path, *, windows: bool | None = None) -> tuple[str, ...]:
    is_windows = (os.name == "nt") if windows is None else windows
    if not is_windows:
        return (str(npm),)
    cli = npm.parent / "node_modules" / "npm" / "bin" / "npm-cli.js"
    if not cli.is_file():
        raise RuntimeError(f"Cannot locate npm-cli.js beside {npm}.")
    return (str(node), str(cli))


def _runtime_from_managed_dir(install_dir: Path, *, version: str, windows: bool) -> NodeRuntime:
    bin_dir = install_dir if windows else install_dir / "bin"
    node = bin_dir / ("node.exe" if windows else "node")
    npm = bin_dir / ("npm.cmd" if windows else "npm")
    resolved_dir = install_dir.resolve()
    if not node.exists() or not npm.exists():
        raise ValueError(f"Managed Node.js installation is incomplete: {install_dir}")
    resolved_node, resolved_npm = node.resolve(), npm.resolve()
    if not resolved_node.is_relative_to(resolved_dir) or not resolved_node.is_file():
        raise NodeRuntimeSecurityError(f"Managed Node.js binary escapes its installation directory: {node}")
    if not resolved_npm.is_relative_to(resolved_dir) or not resolved_npm.is_file():
        raise NodeRuntimeSecurityError(f"Managed npm launcher escapes its installation directory: {npm}")
    if not windows and (not os.access(resolved_node, os.X_OK) or not os.access(resolved_npm, os.X_OK)):
        raise ValueError(f"Managed Node.js binaries are not executable: {bin_dir}")
    if resolved_node.stat().st_size == 0 or resolved_npm.stat().st_size == 0:
        raise ValueError(f"Managed Node.js binaries are empty: {install_dir}")
    npm_cmd = _npm_argv_for_paths(node, npm, windows=windows)
    if windows:
        cli_path = Path(npm_cmd[1]).resolve()
        if not cli_path.is_relative_to(resolved_dir) or not cli_path.is_file():
            raise NodeRuntimeSecurityError(f"Managed npm CLI escapes its installation directory: {npm_cmd[1]}")
        if cli_path.stat().st_size == 0:
            raise ValueError(f"Managed npm CLI is empty: {cli_path}")
    return NodeRuntime(node=node, npm_argv=npm_cmd, bin_dir=bin_dir, version=version, source="managed")


def _verify_runtime(runtime: NodeRuntime, *, expected_version: str) -> None:
    actual_version = probe_node_version(runtime.node)
    if actual_version != expected_version:
        raise RuntimeError(
            f"Managed Node.js version mismatch: expected v{expected_version}, found v{actual_version}."
        )
    if parse_node_version(actual_version) < MIN_NODE_VERSION:
        raise RuntimeError(f"Managed Node.js v{actual_version} does not meet minimum {MIN_NODE_VERSION_TEXT}.")
    _probe_npm_version(runtime)


def _anchor_for_root(root: Path | None) -> tuple[Path, Path]:
    if root is None:
        workspace = Path(get_workspace_root())
        return workspace, workspace / ".runtime" / "node"
    target = Path(root)
    return target.parent, target


def managed_runtime(root: Path | None = None, *, allow_repair: bool = False) -> NodeRuntime | None:
    anchor, target_root = _anchor_for_root(root)
    _ensure_workspace_owned_path(target_root, anchor, "managed Node.js root")
    pointer = target_root / "current.json"
    _ensure_workspace_owned_path(pointer, anchor, "managed Node.js pointer")
    if not pointer.exists():
        return None
    try:
        platform_spec = current_node_platform()
    except RuntimeError:
        return None
    try:
        data = json.loads(pointer.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or data.get("schema") != 1:
            raise ValueError("Invalid managed Node.js selection file.")
        platform_key, version, directory = data.get("platform"), data.get("version"), data.get("directory")
        if not isinstance(platform_key, str) or not platform_key.strip():
            raise ValueError("Managed Node.js selection file is missing platform.")
        if not isinstance(version, str):
            raise ValueError("Managed Node.js selection file is missing version.")
        parsed_version = parse_node_version(version)
        if platform_key != platform_spec.key or parsed_version < MIN_NODE_VERSION:
            return None
        if not isinstance(directory, str) or not _GENERATION_DIR_RE.fullmatch(directory):
            raise ValueError(f"Invalid managed Node.js generation directory: {directory!r}")
        expected_prefix = f"v{version}-{platform_spec.key}"
        if directory != expected_prefix and not directory.startswith(expected_prefix + "-"):
            raise ValueError(f"Managed Node.js directory {directory!r} does not match {expected_prefix!r}.")
        install_dir = target_root / "versions" / directory
        _ensure_workspace_owned_path(install_dir, anchor, "managed Node.js generation")
        if not install_dir.is_dir():
            raise ValueError(f"Managed Node.js directory is missing: {install_dir}")
        runtime = _runtime_from_managed_dir(install_dir, version=version, windows=platform_spec.windows)
        _verify_runtime(runtime, expected_version=version)
        return runtime
    except (CancellationRequested, NodeRuntimeSecurityError):
        raise
    except (OSError, ValueError, RuntimeError, TimeoutError):
        if allow_repair:
            return None
        raise


def _system_runtime() -> tuple[NodeRuntime | None, str | None]:
    node_str = shutil.which("node")
    if not node_str:
        return None, None
    try:
        version = probe_node_version(node_str)
    except CancellationRequested:
        raise
    except (OSError, ValueError, RuntimeError, TimeoutError) as exc:
        return None, f"system Node.js at {node_str} could not be verified ({exc})"
    if parse_node_version(version) < MIN_NODE_VERSION:
        return None, f"system Node.js is v{version} (requires {MIN_NODE_VERSION_TEXT}+)"
    npm_str = shutil.which("npm")
    if not npm_str:
        return None, "npm was not found on PATH"
    node_path, npm_path = Path(node_str), Path(npm_str)
    try:
        npm_cmd = _npm_argv_for_paths(node_path, npm_path)
    except RuntimeError as exc:
        return None, str(exc)
    return NodeRuntime(node=node_path, npm_argv=npm_cmd, bin_dir=node_path.parent, version=version, source="system"), None


def _publish_pointer(root: Path, *, version: str, platform_key: str, directory: str, sha256: str) -> None:
    payload = {"schema": 1, "version": version, "platform": platform_key, "directory": directory, "sha256": sha256}
    temporary = root / f".current-{uuid.uuid4().hex}.json"
    try:
        with temporary.open("x", encoding="utf-8") as stream:
            json.dump(payload, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, root / "current.json")
    finally:
        temporary.unlink(missing_ok=True)


def ensure_managed_runtime(root: Path | None = None, *, dist_base_url: str | None = None,
                           transport: CurlHttpTransport | None = None,
                           node_engine_range: str | None = None) -> tuple[NodeRuntime, str]:
    platform_spec = current_node_platform()
    anchor, target_root = _anchor_for_root(root)
    predicate = (lambda ver: node_version_satisfies(ver, node_engine_range)) if node_engine_range else None
    with _INSTALL_LOCK:
        _ensure_workspace_owned_path(target_root, anchor, "managed Node.js root")
        target_root.mkdir(parents=True, exist_ok=True)
        lock_path = target_root / "node.lock"
        _ensure_workspace_owned_path(lock_path, anchor, "managed Node.js lock")
        with file_lease(lock_path, exclusive=True, timeout=_NODE_LOCK_TIMEOUT_SEC):
            existing = managed_runtime(root, allow_repair=True)
            if existing is not None and (predicate is None or predicate(existing.version)):
                return existing, ""
            versions_dir = target_root / "versions"
            _ensure_workspace_owned_path(versions_dir, anchor, "managed Node.js versions")
            versions_dir.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(prefix=".stage-", dir=versions_dir) as tmp:
                staged = Path(tmp) / "node"
                version, sha256 = download_and_extract_lts(
                    staged, platform_spec=platform_spec, min_version=MIN_NODE_VERSION,
                    dist_base_url=dist_base_url, transport=transport,
                    version_predicate=predicate, requirement_label=str(node_engine_range or ""),
                )
                staged_rt = _runtime_from_managed_dir(staged, version=version, windows=platform_spec.windows)
                _verify_runtime(staged_rt, expected_version=version)
                base_name = f"v{version}-{platform_spec.key}"
                final_dir = versions_dir / base_name
                if final_dir.exists():
                    base_name = f"{base_name}-{uuid.uuid4().hex[:8]}"
                    final_dir = versions_dir / base_name
                staged.rename(final_dir)
            _publish_pointer(target_root, version=version, platform_key=platform_spec.key,
                             directory=base_name, sha256=sha256)
            activated = _runtime_from_managed_dir(final_dir, version=version, windows=platform_spec.windows)
            return activated, f"Installed workspace-managed Node.js v{version} ({platform_spec.key}) into {final_dir}."


def can_auto_install_node() -> bool:
    try:
        current_node_platform()
        return True
    except RuntimeError:
        return False


def find_node_runtime(root: Path | None = None) -> NodeRuntime | None:
    """Resolve an active Node.js runtime without downloading. Prefers managed once installed."""
    managed_rt = managed_runtime(root)
    if managed_rt is not None:
        return managed_rt
    system_rt, _ = _system_runtime()
    return system_rt


def resolve_node_runtime(*, auto_install: bool = False, root: Path | None = None,
                         dist_base_url: str | None = None,
                         transport: CurlHttpTransport | None = None,
                         node_engine_range: str | None = None) -> tuple[NodeRuntime, str]:
    required_range = str(node_engine_range or "").strip()
    try:
        managed_rt = managed_runtime(root)
    except (CancellationRequested, NodeRuntimeSecurityError):
        raise
    except (OSError, ValueError, RuntimeError, TimeoutError):
        if not auto_install:
            raise
        return ensure_managed_runtime(root, dist_base_url=dist_base_url, transport=transport,
                                      node_engine_range=required_range or None)
    if managed_rt is not None:
        if not required_range or node_version_satisfies(managed_rt.version, required_range):
            return managed_rt, ""
        if auto_install:
            return ensure_managed_runtime(root, dist_base_url=dist_base_url, transport=transport,
                                          node_engine_range=required_range)
        raise RuntimeError(
            f"Node.js {required_range} is required (workspace-managed Node.js is v{managed_rt.version})."
        )
    system_rt, system_issue = _system_runtime()
    if system_rt is not None:
        if not required_range or node_version_satisfies(system_rt.version, required_range):
            return system_rt, ""
        system_issue = f"system Node.js is v{system_rt.version} (requires {required_range})"
    if auto_install:
        return ensure_managed_runtime(root, dist_base_url=dist_base_url, transport=transport,
                                      node_engine_range=required_range or None)
    detail = f" ({system_issue})" if system_issue else ""
    req_label = required_range or f"{MIN_NODE_VERSION_TEXT}+"
    try:
        current_node_platform()
    except RuntimeError as platform_exc:
        raise RuntimeError(f"Node.js {req_label} and npm are required{detail}. {platform_exc}") from platform_exc
    raise RuntimeError(
        f"Node.js {req_label} and npm are required{detail}. "
        "Click Install in Settings -> Harness to install a workspace-managed Node.js LTS runtime automatically."
    )


def npm_argv() -> list[str]:
    return list(resolve_node_runtime(auto_install=False)[0].npm_argv)


def node_executable() -> str:
    return str(resolve_node_runtime(auto_install=False)[0].node)


def configure_node_environment(env: dict[str, str], runtime: NodeRuntime | None = None) -> dict[str, str]:
    active = runtime if runtime is not None else find_node_runtime()
    return active.configure_env(env) if active is not None else env


def format_posix_shell_command(argv: list[str], *, cwd: str, runtime: NodeRuntime | None) -> str:
    prefix = f'PATH={shlex.quote(str(runtime.bin_dir))}:"$PATH" ' if runtime and runtime.source == "managed" else ""
    return f"cd {shlex.quote(cwd)} && {prefix}{shlex.join(argv)}"
