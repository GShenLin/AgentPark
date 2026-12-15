"""On-demand pure-Python claude-agent-sdk installation, isolated from core dependencies.

PyPI wheels for claude-agent-sdk bundle a ~360 MB claude executable that AgentPark
never executes (Claude nodes always pass the managed/external CLI via cli_path).
Installing the verified ~420 KB sdist directly into .runtime/harnesses/claude/sdk/
works identically in source runs and frozen Windows builds without pip.
"""
from __future__ import annotations

import hashlib
import importlib
import importlib.util
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import sys
import tarfile
import tempfile
from urllib.parse import urlparse

from src.providers.curl_transport import CurlHttpTransport
from src.workspace_settings import get_workspace_root

PACKAGE_NAME = "claude-agent-sdk"
IMPORT_NAME = "claude_agent_sdk"
MIN_VERSION = (0, 2, 128)
MAX_VERSION_EXCLUSIVE = (0, 3, 0)
DEFAULT_PYPI_BASE_URL = "https://pypi.org"
MAX_METADATA_BYTES = 15 * 1024 * 1024
MAX_ARCHIVE_BYTES = 20 * 1024 * 1024
MAX_EXTRACTED_BYTES = 25 * 1024 * 1024
MAX_EXTRACTED_FILES = 500

_STABLE_VERSION_RE = re.compile(r"^([0-9]+)\.([0-9]+)\.([0-9]+)$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_CLAUDE_RUNTIME_MODULES = (
    "src.harness.adapters.claude",
    "nodes.claude_node.runtime.active_turn",
    "nodes.claude_node.runtime.background_tasks",
    "nodes.claude_node.runtime.live_bridge",
    "nodes.claude_node.runtime.permissions",
    "nodes.claude_node.runtime.session_manager",
)


def default_harness_root() -> Path:
    return Path(get_workspace_root()) / ".runtime" / "harnesses" / "claude"


def sdk_dir(harness_root: Path | None = None) -> Path:
    root = default_harness_root() if harness_root is None else Path(harness_root)
    return root / "sdk"


def has_managed_sdk(harness_root: Path | None = None) -> bool:
    return (sdk_dir(harness_root) / IMPORT_NAME / "__init__.py").is_file()


def installed_sdk_version(harness_root: Path | None = None) -> str | None:
    if not has_managed_sdk(harness_root):
        return None
    manifest_path = sdk_dir(harness_root) / "manifest.json"
    if not manifest_path.is_file():
        return None
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    version = data.get("version") if isinstance(data, dict) else None
    return version if isinstance(version, str) and version else None


def ensure_sdk_on_path(harness_root: Path | None = None) -> bool:
    """Expose the workspace-managed claude_agent_sdk directory on sys.path if present."""
    target = sdk_dir(harness_root)
    if (target / IMPORT_NAME / "__init__.py").is_file():
        resolved = str(target.resolve())
        existing = [
            entry for entry in sys.path
            if os.path.normcase(os.path.abspath(entry)) == os.path.normcase(resolved)
        ]
        if not existing:
            sys.path.insert(0, resolved)
            importlib.invalidate_caches()
        return True
    # An upgrade from the bundled SDK can leave an empty directory on
    # sys.path. Its namespace package has no __init__ or SDK exports.
    spec = importlib.util.find_spec(IMPORT_NAME)
    return spec is not None and spec.origin is not None


def is_sdk_available(harness_root: Path | None = None) -> bool:
    return ensure_sdk_on_path(harness_root)


def unload_sdk(harness_root: Path | None = None) -> None:
    """Detach cached claude_agent_sdk and Claude runtime modules before upgrade/uninstall."""
    target = str(sdk_dir(harness_root).resolve())
    target_norm = os.path.normcase(target)
    sys.path[:] = [
        entry for entry in sys.path
        if os.path.normcase(os.path.abspath(entry)) != target_norm
    ]
    for name in list(sys.modules):
        if name == IMPORT_NAME or name.startswith(IMPORT_NAME + "."):
            sys.modules.pop(name, None)
    for name in _CLAUDE_RUNTIME_MODULES:
        sys.modules.pop(name, None)
    cli_runtime = sys.modules.get("src.web_backend.cli_session_runtime")
    if cli_runtime is not None and hasattr(cli_runtime, "ClaudeSessionManager"):
        cli_runtime.ClaudeSessionManager = None
    importlib.invalidate_caches()


def _parse_stable_version(raw: object) -> tuple[int, int, int] | None:
    if not isinstance(raw, str):
        return None
    match = _STABLE_VERSION_RE.match(raw.strip())
    if not match:
        return None
    return int(match.group(1)), int(match.group(2)), int(match.group(3))


def _sdist_entry(files: object) -> tuple[str, str] | None:
    if not isinstance(files, list):
        return None
    for item in files:
        if not isinstance(item, dict):
            continue
        if item.get("packagetype") != "sdist" or item.get("yanked"):
            continue
        url = item.get("url")
        digests = item.get("digests")
        sha256 = digests.get("sha256") if isinstance(digests, dict) else None
        if (
            isinstance(url, str)
            and urlparse(url).scheme == "https"
            and isinstance(sha256, str)
            and _SHA256_RE.match(sha256.lower())
        ):
            return url, sha256.lower()
    return None


def _select_sdist(metadata: dict) -> tuple[str, str, str]:
    candidates: list[tuple[tuple[int, int, int], str, str, str]] = []
    releases = metadata.get("releases")
    if isinstance(releases, dict):
        for version_str, files in releases.items():
            parsed = _parse_stable_version(version_str)
            if parsed is None or not (MIN_VERSION <= parsed < MAX_VERSION_EXCLUSIVE):
                continue
            entry = _sdist_entry(files)
            if entry is not None:
                candidates.append((parsed, version_str, entry[0], entry[1]))
    if not candidates:
        info = metadata.get("info")
        version_str = info.get("version") if isinstance(info, dict) else None
        parsed = _parse_stable_version(version_str)
        entry = _sdist_entry(metadata.get("urls"))
        if parsed is not None and MIN_VERSION <= parsed < MAX_VERSION_EXCLUSIVE and entry is not None:
            candidates.append((parsed, version_str, entry[0], entry[1]))
    if not candidates:
        min_text = ".".join(map(str, MIN_VERSION))
        max_text = ".".join(map(str, MAX_VERSION_EXCLUSIVE[:2]))
        raise RuntimeError(
            f"No compatible {PACKAGE_NAME} (>={min_text},<{max_text}) source distribution was found on PyPI."
        )
    _, version, url, sha256 = max(candidates, key=lambda item: item[0])
    return version, url, sha256


def _relative_package_path(member_name: str) -> PurePosixPath | None:
    normalized = member_name.replace("\\", "/").lstrip("./")
    if not normalized or normalized.startswith("/"):
        return None
    parts = PurePosixPath(normalized).parts
    if any(part in ("", ".", "..") for part in parts):
        raise ValueError(f"Unsafe archive entry path: {member_name!r}")
    # Support both <top>/src/claude_agent_sdk/... and <top>/claude_agent_sdk/...
    if len(parts) >= 4 and parts[1] == "src" and parts[2] == IMPORT_NAME:
        rel_parts = parts[3:]
    elif len(parts) >= 3 and parts[1] == IMPORT_NAME:
        rel_parts = parts[2:]
    else:
        return None
    if not rel_parts or "_bundled" in rel_parts:
        return None
    return PurePosixPath(*rel_parts)


def _extract_pure_python_package(archive_bytes: bytes, destination: Path) -> int:
    package_root = (destination / IMPORT_NAME).resolve()
    package_root.mkdir(parents=True, exist_ok=True)
    file_count = 0
    total_bytes = 0
    with tarfile.open(fileobj=io.BytesIO(archive_bytes), mode="r:gz") as archive:
        for member in archive.getmembers():
            rel = _relative_package_path(member.name)
            if rel is None:
                continue
            if member.isdir():
                continue
            if not member.isfile():
                raise ValueError(f"Refusing non-regular file in {PACKAGE_NAME} archive: {member.name!r}")
            file_count += 1
            if file_count > MAX_EXTRACTED_FILES:
                raise ValueError(f"{PACKAGE_NAME} archive exceeds {MAX_EXTRACTED_FILES} file limit.")
            if member.size < 0 or total_bytes + member.size > MAX_EXTRACTED_BYTES:
                raise ValueError(f"{PACKAGE_NAME} archive exceeds {MAX_EXTRACTED_BYTES} byte limit.")
            extracted = archive.extractfile(member)
            if extracted is None:
                raise ValueError(f"Could not read member from {PACKAGE_NAME} archive: {member.name!r}")
            payload = extracted.read(MAX_EXTRACTED_BYTES - total_bytes + 1)
            total_bytes += len(payload)
            if total_bytes > MAX_EXTRACTED_BYTES:
                raise ValueError(f"{PACKAGE_NAME} archive exceeds {MAX_EXTRACTED_BYTES} byte limit.")
            out_path = (package_root / Path(*rel.parts)).resolve()
            if not out_path.is_relative_to(package_root):
                raise ValueError(f"Archive entry escapes target directory: {member.name!r}")
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_bytes(payload)
    if not (package_root / "__init__.py").is_file():
        raise RuntimeError(f"{PACKAGE_NAME} archive did not contain {IMPORT_NAME}/__init__.py.")
    return file_count


def install_sdk(
    harness_root: Path | None = None,
    *,
    pypi_base_url: str | None = None,
    transport: CurlHttpTransport | None = None,
) -> str:
    """Download, verify, and atomically stage claude-agent-sdk pure-Python files."""
    root = default_harness_root() if harness_root is None else Path(harness_root)
    root.mkdir(parents=True, exist_ok=True)
    target = sdk_dir(root)

    base = (pypi_base_url or os.environ.get("AGENTPARK_PYPI_BASE_URL") or DEFAULT_PYPI_BASE_URL).rstrip("/")
    client = transport or CurlHttpTransport()
    meta_response = client.request(
        url=f"{base}/pypi/{PACKAGE_NAME}/json",
        method="GET",
        headers={"Accept": "application/json"},
        timeout_sec=30,
        max_response_bytes=MAX_METADATA_BYTES,
    )
    if meta_response.status_code != 200:
        raise RuntimeError(f"PyPI metadata request for {PACKAGE_NAME} failed with HTTP {meta_response.status_code}.")
    version, archive_url, expected_sha256 = _select_sdist(meta_response.json())

    archive_response = client.request(
        url=archive_url,
        method="GET",
        timeout_sec=60,
        max_response_bytes=MAX_ARCHIVE_BYTES,
    )
    if archive_response.status_code != 200:
        raise RuntimeError(f"Downloading {PACKAGE_NAME} {version} failed with HTTP {archive_response.status_code}.")
    archive_bytes = archive_response.content
    actual_sha256 = hashlib.sha256(archive_bytes).hexdigest()
    if actual_sha256 != expected_sha256:
        raise RuntimeError(
            f"SHA-256 verification failed for {PACKAGE_NAME} {version}: "
            f"expected {expected_sha256}, got {actual_sha256}."
        )

    with tempfile.TemporaryDirectory(prefix=".sdk-stage-", dir=root) as tmp:
        staged = Path(tmp) / "sdk"
        file_count = _extract_pure_python_package(archive_bytes, staged)
        manifest = {
            "package": PACKAGE_NAME,
            "version": version,
            "sha256": actual_sha256,
            "source_url": archive_url,
        }
        (staged / "manifest.json").write_text(
            json.dumps(manifest, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        unload_sdk(root)
        previous = Path(tmp) / "previous" if target.exists() else None
        if previous is not None:
            target.rename(previous)
        try:
            staged.rename(target)
        except OSError:
            if previous is not None and previous.exists():
                previous.rename(target)
            raise
    ensure_sdk_on_path(root)
    return f"Installed {PACKAGE_NAME} {version} ({file_count} pure-Python files) into {target}"


def uninstall_sdk(harness_root: Path | None = None) -> bool:
    root = default_harness_root() if harness_root is None else Path(harness_root)
    unload_sdk(root)
    target = sdk_dir(root)
    if not target.exists():
        return False
    shutil.rmtree(target)
    return True
