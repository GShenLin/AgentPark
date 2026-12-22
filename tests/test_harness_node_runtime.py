"""Unit tests for Node.js LTS distribution download, archive safety, and runtime lifecycle."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import hashlib
import io
import json
import os
from pathlib import Path
import tarfile
import zipfile

import pytest

from src.harness import node_archive
from src.harness import node_dist
from src.harness import node_runtime
from src.runtime_cancellation import CancellationRequested


class _FakeResponse:
    def __init__(self, content: bytes, status_code: int = 200, headers: dict[str, str] | None = None):
        self.content = content
        self.status_code = status_code
        self.headers = headers or {}

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")
        return self

    def json(self):
        return json.loads(self.content.decode("utf-8"))


class _FakeTransport:
    def __init__(self, routes: dict[str, bytes | _FakeResponse]):
        self.routes = routes
        self.requested: list[tuple[str, bool]] = []

    def request(self, *, url: str, follow_redirects: bool = True, **kwargs):
        self.requested.append((url, follow_redirects))
        if url not in self.routes:
            return _FakeResponse(b"not found", status_code=404)
        value = self.routes[url]
        return value if isinstance(value, _FakeResponse) else _FakeResponse(value, status_code=200)


def _make_zip(entries: dict[str, bytes], *, symlink_entries: dict[str, str] | None = None) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
        for name, target in (symlink_entries or {}).items():
            info = zipfile.ZipInfo(name)
            info.external_attr = (0o120777 << 16)
            zf.writestr(info, target.encode("utf-8"))
    return buf.getvalue()


def _make_tar_gz(entries: list[tuple[str, bytes]], *, symlinks: list[tuple[str, str]] | None = None) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, data in entries:
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            info.mode = 0o755
            tf.addfile(info, io.BytesIO(data))
        for name, target in symlinks or []:
            info = tarfile.TarInfo(name=name)
            info.type = tarfile.SYMTYPE
            info.linkname = target
            tf.addfile(info)
    return buf.getvalue()


def make_fake_dist_routes(
    version: str,
    platform_spec: node_dist.NodePlatform,
    *,
    base: str = "https://nodejs.org/dist",
    corrupt_sha: bool = False,
) -> dict[str, bytes | _FakeResponse]:
    root = platform_spec.archive_root_dir(version)
    if platform_spec.windows:
        archive = _make_zip({
            f"{root}/node.exe": b"fake-node",
            f"{root}/npm.cmd": b"@echo off\n",
            f"{root}/node_modules/npm/bin/npm-cli.js": b"// npm cli\n",
        })
    else:
        archive = _make_tar_gz([
            (f"{root}/bin/node", b"#!/bin/sh\n"),
            (f"{root}/bin/npm", b"#!/bin/sh\n"),
            (f"{root}/lib/node_modules/npm/bin/npm-cli.js", b"// npm cli\n"),
        ])
    filename = platform_spec.archive_name(version)
    digest = "0" * 64 if corrupt_sha else hashlib.sha256(archive).hexdigest()
    index = [
        {"version": "v27.1.0", "lts": False, "npm": "11.5.0", "files": [platform_spec.index_token]},
        {"version": "v20.19.0", "lts": "Iron", "npm": "10.8.2", "files": [platform_spec.index_token]},
        {"version": f"v{version}", "lts": "Lithium", "npm": "11.21.3", "files": [platform_spec.index_token]},
        {"version": "v22.14.0", "lts": "Jod", "npm": "10.9.2", "files": [platform_spec.index_token]},
    ]
    return {
        f"{base}/index.json": json.dumps(index).encode("utf-8"),
        f"{base}/v{version}/SHASUMS256.txt": f"{digest}  {filename}\n".encode("utf-8"),
        f"{base}/v{version}/{filename}": archive,
    }


def test_select_lts_release_and_shasums_and_https_redirects(monkeypatch, tmp_path):
    spec = node_dist.NodePlatform("win-x64", "win-x64-zip", ".zip", True)
    entries = [
        {"version": "v27.0.0", "lts": False, "npm": "11.5.0", "files": ["win-x64-zip"]},
        {"version": "v24.5.0", "lts": "Krypton", "npm": "11.1.0", "files": ["linux-x64"]},
        {"version": "v22.11.0", "lts": "Jod", "npm": "10.9.0", "files": ["win-x64-zip"]},
        {"version": "v22.16.0", "lts": "Jod", "npm": "10.9.2", "files": ["win-x64-zip"]},
        {"version": "v24.4.0", "lts": "Krypton", "npm": "11.0.0", "files": ["win-x64-zip"]},
    ]
    assert node_dist.select_lts_release(entries, spec, min_version=(22, 12, 0)) == ("24.4.0", "node-v24.4.0-win-x64.zip")

    digest = "a" * 64
    assert node_dist.parse_shasums256(f"{digest} *node-v22.16.0-win-x64.zip\n", "node-v22.16.0-win-x64.zip") == digest
    with pytest.raises(ValueError, match="does not contain"):
        node_dist.parse_shasums256(f"{digest}  other.zip\n", "node-v22.16.0-win-x64.zip")

    monkeypatch.setenv(node_dist.NODE_DIST_URL_ENV, "https://mirror.example.com/node/")
    assert node_dist.resolve_dist_base_url() == "https://mirror.example.com/node"
    monkeypatch.delenv(node_dist.NODE_DIST_URL_ENV, raising=False)
    with pytest.raises(ValueError, match="https required"):
        node_dist.resolve_dist_base_url("http://insecure.example.com/node")

    # Redirects must disable implicit curl redirects and reject downgrade to HTTP.
    downgrade = _FakeTransport({
        "https://nodejs.org/dist/index.json": _FakeResponse(b"", 302, {"Location": "http://evil.example/index.json"}),
    })
    with pytest.raises(ValueError, match="https required"):
        node_dist.download_and_extract_lts(tmp_path / "d1", platform_spec=spec, min_version=(22, 12, 0), transport=downgrade)
    assert downgrade.requested == [("https://nodejs.org/dist/index.json", False)]

    # HTTPS -> HTTPS redirect is allowed cleanly.
    routes = make_fake_dist_routes("26.15.1", spec, base="https://cdn.example.com/dist")
    routes["https://nodejs.org/dist/index.json"] = _FakeResponse(b"", 302, {"Location": "https://cdn.example.com/dist/index.json"})
    routes["https://nodejs.org/dist/v26.15.1/SHASUMS256.txt"] = routes["https://cdn.example.com/dist/v26.15.1/SHASUMS256.txt"]
    routes["https://nodejs.org/dist/v26.15.1/node-v26.15.1-win-x64.zip"] = routes["https://cdn.example.com/dist/v26.15.1/node-v26.15.1-win-x64.zip"]
    https_redirect = _FakeTransport(routes)
    ver, _ = node_dist.download_and_extract_lts(tmp_path / "d2", platform_spec=spec, min_version=(22, 12, 0), transport=https_redirect)
    assert ver == "26.15.1"


def test_unsupported_platforms_report_native_guidance_not_auto_install(tmp_path, monkeypatch):
    monkeypatch.setattr(node_runtime, "get_workspace_root", lambda: str(tmp_path))
    monkeypatch.setattr(node_runtime.shutil, "which", lambda _name: None)
    monkeypatch.setenv("TERMUX_VERSION", "0.118.0")
    with pytest.raises(RuntimeError, match="Android/Termux") as err:
        node_runtime.resolve_node_runtime(auto_install=False)
    assert "Click Install in Settings" not in str(err.value)
    assert node_runtime.can_auto_install_node() is False

    monkeypatch.delenv("TERMUX_VERSION", raising=False)
    monkeypatch.setattr(node_dist, "is_android", lambda: False)
    monkeypatch.setattr(node_dist.platform, "system", lambda: "Linux")
    monkeypatch.setattr(node_dist.platform, "libc_ver", lambda: ("", ""))
    with pytest.raises(RuntimeError, match="glibc Linux") as err2:
        node_runtime.resolve_node_runtime(auto_install=False)
    assert "Click Install in Settings" not in str(err2.value)


def test_archive_extraction_rejects_traversal_chained_cycles_duplicates_and_limits(tmp_path, monkeypatch):
    root = "node-v22.16.0-linux-x64"
    chained_escape = _make_tar_gz(
        [(f"{root}/bin/node", b"ok")],
        symlinks=[(f"{root}/bin/hop", "../sub"), (f"{root}/sub", "../../etc/passwd")],
    )
    with pytest.raises(ValueError, match="Symlink escapes"):
        node_archive.extract_node_archive(chained_escape, expected_root=root, archive_ext=".tar.gz", destination=tmp_path / "c1")

    cyclic = _make_tar_gz(
        [(f"{root}/bin/node", b"ok")],
        symlinks=[(f"{root}/bin/a", "b"), (f"{root}/bin/b", "a")],
    )
    with pytest.raises(ValueError, match="Cyclic symlink"):
        node_archive.extract_node_archive(cyclic, expected_root=root, archive_ext=".tar.gz", destination=tmp_path / "c2")

    dup_tar = _make_tar_gz([(f"{root}/bin/node", b"a"), (f"{root}/bin/node", b"b")])
    with pytest.raises(ValueError, match="Duplicate archive entry"):
        node_archive.extract_node_archive(dup_tar, expected_root=root, archive_ext=".tar.gz", destination=tmp_path / "c3")

    monkeypatch.setattr(node_archive, "MAX_EXTRACTED_ENTRIES", 2)
    too_many = _make_tar_gz([(f"{root}/a", b"1"), (f"{root}/b", b"2"), (f"{root}/c", b"3")])
    with pytest.raises(ValueError, match="entry limit"):
        node_archive.extract_node_archive(too_many, expected_root=root, archive_ext=".tar.gz", destination=tmp_path / "c4")

    monkeypatch.setattr(node_archive, "MAX_EXTRACTED_ENTRIES", 100)
    traversal_zip = _make_zip({"node-v22.16.0-win-x64/../../evil.txt": b"boom"})
    with pytest.raises(ValueError, match="Unsafe archive entry"):
        node_archive.extract_node_archive(
            traversal_zip, expected_root="node-v22.16.0-win-x64", archive_ext=".zip", destination=tmp_path / "z0",
        )

    case_dup_zip = _make_zip({
        "node-v22.16.0-win-x64/node.exe": b"first",
        "node-v22.16.0-win-x64/NODE.EXE": b"second",
    })
    with pytest.raises(ValueError, match="Duplicate archive entry"):
        node_archive.extract_node_archive(
            case_dup_zip, expected_root="node-v22.16.0-win-x64", archive_ext=".zip", destination=tmp_path / "zdup",
        )

    symlink_zip = _make_zip(
        {"node-v22.16.0-win-x64/node.exe": b"ok"},
        symlink_entries={"node-v22.16.0-win-x64/link": "../outside"},
    )
    with pytest.raises(ValueError, match="Refusing symlink"):
        node_archive.extract_node_archive(
            symlink_zip, expected_root="node-v22.16.0-win-x64", archive_ext=".zip", destination=tmp_path / "z1",
        )

    created_links: list[tuple[str, Path]] = []
    monkeypatch.setattr(node_archive.os, "symlink", lambda src, dst: created_links.append((src, Path(dst))))
    valid_tar = _make_tar_gz(
        [(f"{root}/bin/node", b"ok"), (f"{root}/lib/node_modules/npm/bin/npm-cli.js", b"// npm")],
        symlinks=[(f"{root}/bin/npm", "../lib/node_modules/npm/bin/npm-cli.js")],
    )
    node_archive.extract_node_archive(valid_tar, expected_root=root, archive_ext=".tar.gz", destination=tmp_path / "t_ok")
    assert created_links == [("../lib/node_modules/npm/bin/npm-cli.js", (tmp_path / "t_ok" / "bin" / "npm").resolve())]


def test_managed_priority_corrupt_repair_and_system_without_npm(tmp_path, monkeypatch):
    spec = node_dist.current_node_platform()
    routes = make_fake_dist_routes("26.15.1", spec)
    transport = _FakeTransport(routes)
    monkeypatch.setattr(node_runtime, "get_workspace_root", lambda: str(tmp_path))

    # System has node >= 22.12.0 but NO npm -> must not select system runtime.
    sys_dir = tmp_path / "sys_only_node"
    sys_dir.mkdir()
    sys_node = sys_dir / ("node.exe" if spec.windows else "node")
    sys_node.write_bytes(b"real-node")
    monkeypatch.setattr(node_runtime.shutil, "which", lambda name: str(sys_node) if name == "node" else None)

    def fake_probe(argv, *, cwd, timeout, env=None):
        if Path(argv[0]).resolve() == sys_node.resolve():
            return "v24.10.0\n"
        if len(argv) == 2 and argv[1] == "--version":
            return "v26.15.1\n"
        return "11.21.3\n"

    monkeypatch.setattr(node_runtime, "run_process", fake_probe)
    with pytest.raises(RuntimeError, match="npm was not found"):
        node_runtime.resolve_node_runtime(auto_install=False)

    # Install managed runtime.
    rt, note = node_runtime.resolve_node_runtime(auto_install=True, transport=transport)
    assert rt.source == "managed"
    assert "v26.15.1" in note
    assert len(transport.requested) == 3

    # Even if system Node + npm later appear, managed runtime keeps priority!
    sys_npm = sys_dir / ("npm.cmd" if spec.windows else "npm")
    sys_npm.write_bytes(b"npm")
    if spec.windows:
        cli = sys_dir / "node_modules" / "npm" / "bin" / "npm-cli.js"
        cli.parent.mkdir(parents=True)
        cli.write_bytes(b"// cli")
    monkeypatch.setattr(
        node_runtime.shutil, "which",
        lambda name: str(sys_node) if name == "node" else (str(sys_npm) if name == "npm" else None),
    )
    found = node_runtime.find_node_runtime()
    assert found is not None and found.source == "managed" and found == rt

    # Corrupting managed binaries to 0 bytes fails on read-only path and repairs on auto_install=True!
    rt.node.write_bytes(b"")
    with pytest.raises(ValueError, match="empty"):
        node_runtime.resolve_node_runtime(auto_install=False)
    repaired, repair_note = node_runtime.resolve_node_runtime(auto_install=True, transport=transport)
    assert repaired.source == "managed"
    assert repaired.node.stat().st_size > 0
    assert repaired.bin_dir != rt.bin_dir
    assert "Installed workspace-managed Node.js v26.15.1" in repair_note
    assert len(transport.requested) == 6


def test_redirected_dot_runtime_is_rejected_before_mkdir_or_lock(tmp_path, monkeypatch):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    dot_runtime = workspace / ".runtime"
    dot_runtime.mkdir()
    monkeypatch.setattr(node_runtime, "get_workspace_root", lambda: str(workspace))
    monkeypatch.setattr(node_runtime, "_is_redirect", lambda path: path == dot_runtime)
    with pytest.raises(node_runtime.NodeRuntimeSecurityError, match="Refusing redirected"):
        node_runtime.ensure_managed_runtime()
    assert not (dot_runtime / "node").exists()


def test_prepend_path_merges_windows_case_variants_and_handles_spaces(tmp_path):
    spaced = tmp_path / "dir with spaces" / "node bin"
    spaced.mkdir(parents=True)
    if os.name == "nt":
        env = {"Path": r"C:\Alpha;C:\Beta", "PATH": r"C:\Beta;C:\Gamma"}
        node_runtime.prepend_path(env, spaced)
        assert "PATH" not in env
        parts = env["Path"].split(os.pathsep)
        assert parts == [str(spaced), r"C:\Alpha", r"C:\Beta", r"C:\Gamma"]
        node_runtime.prepend_path(env, spaced)
        assert env["Path"].split(os.pathsep) == parts
    else:
        env = {"PATH": "/usr/bin:/bin:/usr/bin"}
        node_runtime.prepend_path(env, spaced)
        assert env["PATH"].split(os.pathsep) == [str(spaced), "/usr/bin", "/bin"]


def test_corrupt_sha_concurrent_install_malformed_pointer_and_cancellation(tmp_path, monkeypatch):
    spec = node_dist.current_node_platform()
    monkeypatch.setattr(node_runtime, "get_workspace_root", lambda: str(tmp_path))

    # Corrupt SHA-256 aborts cleanly without publishing current.json.
    bad_transport = _FakeTransport(make_fake_dist_routes("26.15.1", spec, corrupt_sha=True))
    with pytest.raises(RuntimeError, match="SHA-256 verification failed"):
        node_runtime.ensure_managed_runtime(transport=bad_transport)
    assert not (tmp_path / ".runtime" / "node" / "current.json").exists()

    # Malformed current.json missing platform/version raises instead of silently falling back.
    pointer = tmp_path / ".runtime" / "node" / "current.json"
    pointer.parent.mkdir(parents=True, exist_ok=True)
    pointer.write_text(json.dumps({"schema": 1}), encoding="utf-8")
    with pytest.raises(ValueError, match="missing platform"):
        node_runtime.managed_runtime()
    pointer.unlink()

    # Concurrent multi-threaded installs download exactly once (3 HTTP requests) and publish once.
    good_transport = _FakeTransport(make_fake_dist_routes("26.15.1", spec))
    monkeypatch.setattr(
        node_runtime, "run_process",
        lambda argv, **kw: "v26.15.1\n" if len(argv) == 2 and argv[1] == "--version" else "11.21.3\n",
    )
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda _: node_runtime.ensure_managed_runtime(transport=good_transport), range(4)))
    assert len(good_transport.requested) == 3
    assert sum(1 for _, note in results if note) == 1
    assert len({rt.bin_dir for rt, _ in results}) == 1

    # CancellationRequested must propagate untouched rather than being treated as corrupt/missing.
    monkeypatch.setattr(node_runtime, "probe_node_version", lambda _p: (_ for _ in ()).throw(CancellationRequested("cancelled")))
    with pytest.raises(CancellationRequested):
        node_runtime.resolve_node_runtime(auto_install=True)
