"""Official Node.js LTS platform mapping, HTTPS download, and SHA-256 verification."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import platform
import re
import sys
from urllib.parse import urljoin, urlparse

from src.providers.curl_transport import CurlHttpTransport, CurlResponse
from .node_archive import extract_node_archive

DEFAULT_NODE_DIST_URL = "https://nodejs.org/dist"
NODE_DIST_URL_ENV = "AGENTPARK_NODE_DIST_URL"

MAX_INDEX_BYTES = 16 * 1024 * 1024
MAX_SHASUMS_BYTES = 256 * 1024
MAX_ARCHIVE_BYTES = 128 * 1024 * 1024
MAX_REDIRECTS = 5

_STABLE_NODE_VERSION_RE = re.compile(r"^v?([0-9]+)\.([0-9]+)\.([0-9]+)$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})


@dataclass(frozen=True)
class NodePlatform:
    key: str
    index_token: str
    archive_ext: str
    windows: bool

    def archive_name(self, version: str) -> str:
        return f"node-v{version}-{self.key}{self.archive_ext}"

    def archive_root_dir(self, version: str) -> str:
        return f"node-v{version}-{self.key}"


_PLATFORMS: dict[tuple[str, str], NodePlatform] = {
    ("Windows", "x64"): NodePlatform("win-x64", "win-x64-zip", ".zip", True),
    ("Windows", "arm64"): NodePlatform("win-arm64", "win-arm64-zip", ".zip", True),
    ("Darwin", "x64"): NodePlatform("darwin-x64", "osx-x64-tar", ".tar.gz", False),
    ("Darwin", "arm64"): NodePlatform("darwin-arm64", "osx-arm64-tar", ".tar.gz", False),
    ("Linux", "x64"): NodePlatform("linux-x64", "linux-x64", ".tar.gz", False),
    ("Linux", "arm64"): NodePlatform("linux-arm64", "linux-arm64", ".tar.gz", False),
}

_ARCH_ALIASES = {
    "amd64": "x64",
    "x86_64": "x64",
    "x64": "x64",
    "arm64": "arm64",
    "aarch64": "arm64",
}


def is_android() -> bool:
    return (
        sys.platform == "android"
        or hasattr(sys, "getandroidapilevel")
        or "TERMUX_VERSION" in os.environ
    )


def current_node_platform() -> NodePlatform:
    if is_android():
        raise RuntimeError(
            "Automatic Node.js installation is not supported on Android/Termux. "
            "Install Node.js 22.12+ with Termux (pkg install nodejs-lts)."
        )
    system = platform.system()
    if system == "Linux":
        libc_name, _ = platform.libc_ver()
        if libc_name != "glibc":
            raise RuntimeError(
                "Automatic Node.js installation requires a glibc Linux host. "
                "Install Node.js 22.12+ with your system package manager."
            )
    arch = _ARCH_ALIASES.get(platform.machine().lower())
    spec = _PLATFORMS.get((system, arch or ""))
    if spec is None:
        raise RuntimeError(
            f"Automatic Node.js installation is not supported on {system}/{platform.machine()}. "
            "Install Node.js 22.12+ manually and add node and npm to PATH."
        )
    return spec


def parse_node_version(raw: object) -> tuple[int, int, int]:
    if not isinstance(raw, str):
        raise ValueError(f"Invalid Node.js version: {raw!r}")
    match = _STABLE_NODE_VERSION_RE.match(raw.strip())
    if not match:
        raise ValueError(f"Invalid Node.js version: {raw!r}")
    return int(match.group(1)), int(match.group(2)), int(match.group(3))


def _validate_https_url(url: str) -> str:
    parsed = urlparse(url)
    if parsed.scheme != "https" or not parsed.netloc:
        raise ValueError(f"Invalid Node.js distribution URL (https required): {url!r}")
    return url


def resolve_dist_base_url(dist_base_url: str | None = None) -> str:
    raw = (dist_base_url or os.environ.get(NODE_DIST_URL_ENV) or DEFAULT_NODE_DIST_URL).strip()
    return _validate_https_url(raw).rstrip("/")


def _https_get(
    client: CurlHttpTransport,
    url: str,
    *,
    timeout_sec: float,
    max_response_bytes: int,
    headers: dict[str, str] | None = None,
) -> CurlResponse:
    current = _validate_https_url(url)
    for _ in range(MAX_REDIRECTS + 1):
        response = client.request(
            url=current,
            method="GET",
            headers=headers,
            timeout_sec=timeout_sec,
            max_response_bytes=max_response_bytes,
            follow_redirects=False,
        )
        status = response.status_code
        if status in _REDIRECT_STATUSES:
            location = next(
                (str(value).strip() for key, value in response.headers.items() if str(key).lower() == "location"),
                "",
            )
            if not location:
                raise RuntimeError(f"Redirect response ({status}) missing Location header for {current}.")
            current = _validate_https_url(urljoin(current, location))
            continue
        response.raise_for_status()
        if status != 200:
            raise RuntimeError(f"Unexpected HTTP status {status} from {current}.")
        return response
    raise RuntimeError(f"Too many HTTPS redirects (>{MAX_REDIRECTS}) while fetching {url}.")


def select_lts_release(
    index_entries: object,
    platform_spec: NodePlatform,
    *,
    min_version: tuple[int, int, int],
    version_predicate: Callable[[str], bool] | None = None,
    requirement_label: str = "",
) -> tuple[str, str]:
    if not isinstance(index_entries, list):
        raise ValueError("Node.js distribution index must be a JSON array.")
    candidates: list[tuple[tuple[int, int, int], str]] = []
    for entry in index_entries:
        if not isinstance(entry, dict):
            continue
        lts = entry.get("lts")
        npm_ver = entry.get("npm")
        files = entry.get("files")
        if (
            not isinstance(lts, str) or not lts.strip()
            or not isinstance(npm_ver, str) or not npm_ver.strip()
            or not isinstance(files, list) or platform_spec.index_token not in files
        ):
            continue
        try:
            parsed = parse_node_version(entry.get("version"))
        except ValueError:
            continue
        if parsed >= min_version:
            text = ".".join(str(part) for part in parsed)
            if version_predicate is None or version_predicate(text):
                candidates.append((parsed, text))
    if not candidates:
        min_text = ".".join(str(part) for part in min_version)
        req = f" matching {requirement_label}" if requirement_label else f" (>={min_text})"
        raise RuntimeError(
            f"No Node.js LTS release{req} with npm was found for {platform_spec.key}."
        )
    _, version = max(candidates, key=lambda item: item[0])
    return version, platform_spec.archive_name(version)


def parse_shasums256(content: str, filename: str) -> str:
    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        parts = line.split(None, 1)
        if len(parts) != 2:
            continue
        digest, name = parts[0].lower(), parts[1].lstrip("*").strip()
        if name == filename:
            if not _SHA256_RE.match(digest):
                raise ValueError(f"Malformed SHA-256 digest for {filename} in SHASUMS256.txt.")
            return digest
    raise ValueError(f"SHASUMS256.txt does not contain a checksum for {filename}.")


def download_and_extract_lts(
    destination: Path,
    *,
    platform_spec: NodePlatform,
    min_version: tuple[int, int, int],
    dist_base_url: str | None = None,
    transport: CurlHttpTransport | None = None,
    version_predicate: Callable[[str], bool] | None = None,
    requirement_label: str = "",
) -> tuple[str, str]:
    """Fetch official Node.js LTS metadata, verify SHA-256, and extract into destination."""
    base = resolve_dist_base_url(dist_base_url)
    client = transport or CurlHttpTransport()

    index_resp = _https_get(
        client, f"{base}/index.json", headers={"Accept": "application/json"},
        timeout_sec=30, max_response_bytes=MAX_INDEX_BYTES,
    )
    version, filename = select_lts_release(
        index_resp.json(),
        platform_spec,
        min_version=min_version,
        version_predicate=version_predicate,
        requirement_label=requirement_label,
    )

    shasums_resp = _https_get(
        client, f"{base}/v{version}/SHASUMS256.txt",
        timeout_sec=30, max_response_bytes=MAX_SHASUMS_BYTES,
    )
    expected_sha256 = parse_shasums256(shasums_resp.content.decode("utf-8"), filename)

    archive_resp = _https_get(
        client, f"{base}/v{version}/{filename}",
        timeout_sec=300, max_response_bytes=MAX_ARCHIVE_BYTES,
    )
    archive_bytes = archive_resp.content
    actual_sha256 = hashlib.sha256(archive_bytes).hexdigest()
    if actual_sha256 != expected_sha256:
        raise RuntimeError(
            f"SHA-256 verification failed for {filename}: "
            f"expected {expected_sha256}, got {actual_sha256}."
        )

    extract_node_archive(
        archive_bytes,
        expected_root=platform_spec.archive_root_dir(version),
        archive_ext=platform_spec.archive_ext,
        destination=destination,
    )
    return version, actual_sha256
