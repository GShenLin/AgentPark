"""Tests for npm engines.node SemVer range evaluation and automatic Node LTS upgrade on EBADENGINE."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from src.harness import install_manager, node_dist, node_runtime
from src.harness.node_engine_range import extract_required_node_engine, node_version_satisfies


@pytest.mark.parametrize(
    "version,spec,expected",
    [
        ("24.20.0", "^24.22.3 || >=26.13.1", False),
        ("24.22.3", "^24.22.3 || >=26.13.1", True),
        ("24.25.0", "^24.22.3 || >=26.13.1", True),
        ("25.0.0", "^24.22.3 || >=26.13.1", False),
        ("26.13.0", "^24.22.3 || >=26.13.1", False),
        ("26.13.1", "^24.22.3 || >=26.13.1", True),
        ("26.15.1", "^24.22.3 || >=26.13.1", True),
        ("22.14.0", ">=22.12.0 <24.0.0", True),
        ("24.0.0", ">=22.12.0 <24.0.0", False),
        ("22.12.5", "~22.12.0", True),
        ("22.13.0", "~22.12.0", False),
        ("24.20.0", "24.x", True),
        ("24.20.0", "22.12.0 - 24.22.0", True),
    ],
)
def test_node_version_satisfies_npm_engine_ranges(version: str, spec: str, expected: bool):
    assert node_version_satisfies(version, spec) is expected


def test_extract_required_node_engine_parses_npm_ebadengine_output():
    stderr = (
        "Harness exited with code 1: npm error code EBADENGINE\n"
        "npm error engine Unsupported engine\n"
        'npm error notsup Required: {"node":"^24.22.3 || >=26.13.1"}\n'
        'npm error notsup Actual:   {"node":"v24.20.0","npm":"11.19.0"}\n'
    )
    assert extract_required_node_engine(stderr) == "^24.22.3 || >=26.13.1"
    assert extract_required_node_engine("npm error code ENOTFOUND") == ""


def test_select_lts_release_respects_engine_predicate():
    platform = node_dist.NodePlatform("win-x64", "win-x64-zip", ".zip", True)
    entries = [
        {"version": "v26.15.1", "lts": "Argon", "npm": "11.20.0", "files": ["win-x64-zip"]},
        {"version": "v24.22.5", "lts": "Krypton", "npm": "11.19.0", "files": ["win-x64-zip"]},
        {"version": "v24.20.0", "lts": "Krypton", "npm": "11.19.0", "files": ["win-x64-zip"]},
    ]
    ver, _ = node_dist.select_lts_release(
        entries,
        platform,
        min_version=(22, 12, 0),
        version_predicate=lambda v: node_version_satisfies(v, "^24.22.3"),
        requirement_label="^24.22.3",
    )
    assert ver == "24.22.5"


def test_resolve_node_runtime_auto_upgrades_when_system_node_fails_engine_range(monkeypatch, tmp_path):
    old_system = node_runtime.NodeRuntime(
        node=tmp_path / "sys" / "node.exe",
        npm_argv=("npm",),
        bin_dir=tmp_path / "sys",
        version="24.20.0",
        source="system",
    )
    new_managed = node_runtime.NodeRuntime(
        node=tmp_path / "managed" / "node.exe",
        npm_argv=(str(tmp_path / "managed" / "node.exe"), "npm-cli.js"),
        bin_dir=tmp_path / "managed",
        version="26.15.1",
        source="managed",
    )
    monkeypatch.setattr(node_runtime, "managed_runtime", lambda root=None, allow_repair=False: None)
    monkeypatch.setattr(node_runtime, "_system_runtime", lambda: (old_system, None))
    seen: list[str | None] = []

    def fake_ensure(root=None, *, dist_base_url=None, transport=None, node_engine_range=None):
        seen.append(node_engine_range)
        return new_managed, "Installed workspace-managed Node.js v26.15.1."

    monkeypatch.setattr(node_runtime, "ensure_managed_runtime", fake_ensure)

    rt, note = node_runtime.resolve_node_runtime(
        auto_install=True,
        node_engine_range="^24.22.3 || >=26.13.1",
    )
    assert rt == new_managed
    assert seen == ["^24.22.3 || >=26.13.1"]
    assert "26.15.1" in note


def test_npm_mutation_retries_with_managed_node_on_ebadengine(monkeypatch, tmp_path):
    prefix = tmp_path / ".runtime" / "harnesses" / "deepseek_harness"
    pkg_dir = prefix / "node_modules" / "@deepseek-ai" / "dsh"
    pkg_dir.mkdir(parents=True)
    (pkg_dir / "package.json").write_text(json.dumps({"name": "@deepseek-ai/dsh", "version": "0.2.2-rc.5"}), encoding="utf-8")

    old_rt = node_runtime.NodeRuntime(
        node=tmp_path / "old" / "node.exe",
        npm_argv=("old-npm",),
        bin_dir=tmp_path / "old",
        version="24.20.0",
        source="system",
    )
    new_rt = node_runtime.NodeRuntime(
        node=tmp_path / "new" / "node.exe",
        npm_argv=("new-npm",),
        bin_dir=tmp_path / "new",
        version="26.15.1",
        source="managed",
    )
    calls: list[list[str]] = []

    def fake_run_process(argv, **_kwargs):
        calls.append(list(argv))
        if argv[0] == "old-npm":
            raise RuntimeError(
                'Harness exited with code 1: npm error code EBADENGINE\n'
                'npm error notsup Required: {"node":"^24.22.3 || >=26.13.1"}\n'
                'npm error notsup Actual:   {"node":"v24.20.0","npm":"11.19.0"}\n'
            )
        (pkg_dir / "package.json").write_text(json.dumps({"name": "@deepseek-ai/dsh", "version": "0.3.0-rc.4"}), encoding="utf-8")
        return "added 1 package"

    monkeypatch.setattr(install_manager, "run_process", fake_run_process)
    monkeypatch.setattr(
        install_manager,
        "resolve_node_runtime",
        lambda *, auto_install=False, node_engine_range=None, **kw: (new_rt, "Installed Node v26.15.1"),
    )

    inst = install_manager.NpmInstallation(prefix, prefix, False, "@deepseek-ai/dsh")
    output = install_manager._run_npm_mutation("deepseek_harness", inst, "upgrade", "0.3.0-rc.4", runtime=old_rt)

    assert len(calls) == 2
    assert calls[0][0] == "old-npm"
    assert calls[1][0] == "new-npm"
    assert "Installed Node v26.15.1" in output
    assert "added 1 package" in output
