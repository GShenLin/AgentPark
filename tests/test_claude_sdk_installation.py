"""Unit tests for on-demand pure-Python claude-agent-sdk installation."""
from __future__ import annotations

import hashlib
import io
import json
from pathlib import Path
import sys
import tarfile
from types import SimpleNamespace

import pytest

from src.harness import claude_sdk
from src.harness import install_manager as manager
from src.harness.registry import descriptor


def test_legacy_empty_sdk_directory_does_not_count_as_installed(tmp_path, monkeypatch):
    deploy = tmp_path / "deploy"
    (deploy / "claude_agent_sdk" / "_bundled").mkdir(parents=True)
    monkeypatch.setattr(sys, "path", [str(deploy)])
    monkeypatch.delitem(sys.modules, "claude_agent_sdk", raising=False)
    assert not claude_sdk.is_sdk_available(tmp_path / "harness")


def _make_sdist_tarball(files: dict[str, bytes], *, extra_members: list[tarfile.TarInfo] | None = None) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as archive:
        for name, content in files.items():
            info = tarfile.TarInfo(name=name)
            info.size = len(content)
            archive.addfile(info, io.BytesIO(content))
        for member in extra_members or []:
            archive.addfile(member)
    return buf.getvalue()


class _FakeTransport:
    def __init__(self, metadata: dict, archive_bytes: bytes, *, archive_url: str = "https://files.pythonhosted.org/claude_agent_sdk-0.2.193.tar.gz"):
        self.metadata = metadata
        self.archive_bytes = archive_bytes
        self.archive_url = archive_url
        self.calls: list[str] = []

    def request(self, *, url: str, method: str = "GET", **kwargs):
        self.calls.append(url)
        if url.endswith("/pypi/claude-agent-sdk/json"):
            return SimpleNamespace(status_code=200, json=lambda: self.metadata, content=b"")
        if url == self.archive_url:
            return SimpleNamespace(status_code=200, content=self.archive_bytes)
        return SimpleNamespace(status_code=404, content=b"", json=lambda: {})


def _sample_metadata(archive_bytes: bytes, *, version: str = "0.2.193", url: str = "https://files.pythonhosted.org/claude_agent_sdk-0.2.193.tar.gz"):
    digest = hashlib.sha256(archive_bytes).hexdigest()
    return {
        "info": {"version": "0.3.0"},
        "releases": {
            "0.2.127": [{"packagetype": "sdist", "url": "https://files.pythonhosted.org/old.tar.gz", "digests": {"sha256": "0" * 64}}],
            "0.2.190": [{"packagetype": "sdist", "url": "https://files.pythonhosted.org/yanked.tar.gz", "yanked": True, "digests": {"sha256": "1" * 64}}],
            "0.2.192rc1": [{"packagetype": "sdist", "url": "https://files.pythonhosted.org/rc.tar.gz", "digests": {"sha256": "2" * 64}}],
            version: [
                {"packagetype": "bdist_wheel", "url": "https://files.pythonhosted.org/huge.whl", "digests": {"sha256": "3" * 64}},
                {"packagetype": "sdist", "url": url, "digests": {"sha256": digest}},
            ],
            "0.3.0": [{"packagetype": "sdist", "url": "https://files.pythonhosted.org/breaking.tar.gz", "digests": {"sha256": "4" * 64}}],
        },
    }


def test_install_upgrade_and_uninstall_pure_python_sdk_skips_bundled(tmp_path):
    harness_root = tmp_path / "claude"
    tarball = _make_sdist_tarball({
        "claude_agent_sdk-0.2.193/src/claude_agent_sdk/__init__.py": b"__version__ = '0.2.193'\nMARKER = 'pure-sdist'\n",
        "claude_agent_sdk-0.2.193/src/claude_agent_sdk/_bundled/claude.exe": b"should-not-be-extracted",
        "claude_agent_sdk-0.2.193/README.md": b"ignored",
    })
    transport = _FakeTransport(_sample_metadata(tarball), tarball)
    try:
        summary = claude_sdk.install_sdk(harness_root, transport=transport)
        assert "0.2.193" in summary
        assert claude_sdk.has_managed_sdk(harness_root)
        assert claude_sdk.installed_sdk_version(harness_root) == "0.2.193"
        assert not (claude_sdk.sdk_dir(harness_root) / "claude_agent_sdk" / "_bundled").exists()

        # Re-import from managed path
        claude_sdk.unload_sdk(harness_root)
        assert claude_sdk.ensure_sdk_on_path(harness_root)
        import importlib
        mod = importlib.import_module("claude_agent_sdk")
        assert mod.MARKER == "pure-sdist"
        assert Path(mod.__file__).is_relative_to(claude_sdk.sdk_dir(harness_root).resolve())

        # Uninstall cleans files and sys.modules/sys.path
        assert claude_sdk.uninstall_sdk(harness_root) is True
        assert not claude_sdk.has_managed_sdk(harness_root)
        assert "claude_agent_sdk" not in sys.modules
        assert str(claude_sdk.sdk_dir(harness_root).resolve()) not in sys.path
    finally:
        claude_sdk.unload_sdk(harness_root)


def test_install_sdk_rejects_sha256_mismatch(tmp_path):
    harness_root = tmp_path / "claude"
    tarball = _make_sdist_tarball({
        "claude_agent_sdk-0.2.193/src/claude_agent_sdk/__init__.py": b"__version__ = '0.2.193'\n",
    })
    metadata = _sample_metadata(tarball)
    metadata["releases"]["0.2.193"][1]["digests"]["sha256"] = "a" * 64
    transport = _FakeTransport(metadata, tarball)

    with pytest.raises(RuntimeError, match="SHA-256 verification failed"):
        claude_sdk.install_sdk(harness_root, transport=transport)
    assert not claude_sdk.has_managed_sdk(harness_root)


def test_extract_rejects_path_traversal_and_symlinks(tmp_path):
    bad_path = _make_sdist_tarball({
        "claude_agent_sdk-0.2.193/src/claude_agent_sdk/../../evil.py": b"bad",
    })
    with pytest.raises(ValueError, match="Unsafe archive entry"):
        claude_sdk._extract_pure_python_package(bad_path, tmp_path / "out1")

    symlink = tarfile.TarInfo(name="claude_agent_sdk-0.2.193/src/claude_agent_sdk/link.py")
    symlink.type = tarfile.SYMTYPE
    symlink.linkname = "/etc/passwd"
    bad_link = _make_sdist_tarball(
        {"claude_agent_sdk-0.2.193/src/claude_agent_sdk/__init__.py": b""},
        extra_members=[symlink],
    )
    with pytest.raises(ValueError, match="non-regular file"):
        claude_sdk._extract_pure_python_package(bad_link, tmp_path / "out2")


def test_install_manager_wires_claude_sdk_lifecycle(tmp_path, monkeypatch):
    from src.harness.node_runtime import NodeRuntime
    fake_rt = NodeRuntime(Path("/node"), ("node", "npm-cli.js"), Path("/"), "24.0.0", "system")
    monkeypatch.setattr(manager, "get_workspace_root", lambda: str(tmp_path))
    monkeypatch.setattr(manager, "resolve_node_runtime", lambda **kwargs: (fake_rt, ""))
    monkeypatch.setattr(manager, "find_node_runtime", lambda: fake_rt)
    monkeypatch.setattr(manager, "node_executable", lambda: "/node")

    root = manager.install_root("claude")
    spec = descriptor("claude")
    sdk_events: list[tuple[str, Path]] = []

    def fake_install_sdk(target_root: Path) -> str:
        sdk_events.append(("install", target_root))
        pkg = claude_sdk.sdk_dir(target_root) / "claude_agent_sdk"
        pkg.mkdir(parents=True, exist_ok=True)
        (pkg / "__init__.py").write_text("__version__ = '0.2.193'\n", encoding="utf-8")
        return "Installed claude-agent-sdk 0.2.193"

    def fake_uninstall_sdk(target_root: Path) -> bool:
        sdk_events.append(("uninstall", target_root))
        if claude_sdk.sdk_dir(target_root).exists():
            import shutil
            shutil.rmtree(claude_sdk.sdk_dir(target_root))
            return True
        return False

    monkeypatch.setattr(claude_sdk, "install_sdk", fake_install_sdk)
    monkeypatch.setattr(claude_sdk, "uninstall_sdk", fake_uninstall_sdk)
    monkeypatch.setattr(claude_sdk, "is_sdk_available", lambda r: claude_sdk.has_managed_sdk(r))

    def fake_run_process(argv, *, cwd, timeout):
        if argv[-1] == "--version":
            return "2.1.91 (Claude Code)"
        pkg_dir = root / "node_modules" / spec.package
        if "uninstall" in argv:
            import shutil
            shutil.rmtree(pkg_dir, ignore_errors=True)
            return "uninstalled"
        pkg_dir.mkdir(parents=True, exist_ok=True)
        (pkg_dir / "cli.js").write_text("", encoding="utf-8")
        (pkg_dir / "package.json").write_text(
            json.dumps({"name": spec.package, "version": "2.1.91", "bin": {"claude": "cli.js"}}),
            encoding="utf-8",
        )
        return "npm installed"

    monkeypatch.setattr(manager, "run_process", fake_run_process)

    # Install CLI + SDK
    installed = manager.mutate_installation("claude", "install")
    assert installed["harness"]["status"] == "ready"
    assert sdk_events == [("install", root)]
    assert "Installed claude-agent-sdk 0.2.193" in installed["output"]

    # If SDK is missing while CLI exists, inspection reports error so UI exposes Install
    fake_uninstall_sdk(root)
    checked = manager.check_installation("claude")
    assert checked["status"] == "error"
    assert "Claude Agent SDK is not installed" in checked["error"]

    # Re-install restores ready; uninstall removes both CLI and SDK
    manager.mutate_installation("claude", "install")
    removed = manager.mutate_installation("claude", "uninstall")
    assert removed["harness"]["status"] == "missing"
    assert sdk_events[-1] == ("uninstall", root)
    assert not claude_sdk.has_managed_sdk(root)
