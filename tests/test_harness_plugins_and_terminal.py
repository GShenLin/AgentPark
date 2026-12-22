from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace
import subprocess

from fastapi.testclient import TestClient
import pytest

from src.harness.plugins.dsh_plugins import DeepSeekHarnessPluginManager
from src.harness.plugins.marketplace_cli_plugins import (
    ClaudePluginManager,
    CodexPluginManager,
    MiniMaxCodePluginManager,
)
from src.harness.plugins.runtime_cli_plugins import (
    AntigravityPluginManager,
    HermesPluginManager,
    OpenClawPluginManager,
)
from src.harness.plugins.text_cli_plugins import (
    OpenCodePluginManager,
    PiPackagePluginManager,
    QwenCodePluginManager,
)
from src.harness.plugins.registry import supports_plugins
from src.harness.terminal_launch import (
    interactive_launch_spec,
    launch_harness_terminal,
    supports_terminal_launch,
)


def test_capability_flags_match_interactive_and_plugin_harnesses():
    assert supports_terminal_launch("deepseek_harness") is True
    assert supports_terminal_launch("codex") is True
    assert supports_terminal_launch("claude") is True
    assert supports_terminal_launch("hermes_agent") is True
    assert supports_terminal_launch("codex_acp") is False
    assert supports_terminal_launch("claude_acp") is False
    assert supports_terminal_launch("agentpark") is False
    assert supports_terminal_launch("kit") is False

    assert supports_plugins("deepseek_harness") is True
    assert supports_plugins("claude") is True
    assert supports_plugins("codex") is True
    assert supports_plugins("minimax_code") is True
    assert supports_plugins("openclaw") is True
    assert supports_plugins("opencode") is True
    assert supports_plugins("antigravity") is True
    assert supports_plugins("gemini_cli") is True
    assert supports_plugins("qwen_code") is True
    assert supports_plugins("pi") is True
    assert supports_plugins("hermes_agent") is True
    assert supports_plugins("workbuddy_cli") is True
    assert supports_plugins("codex_acp") is False
    assert supports_plugins("ark_cli") is False
    assert supports_plugins("kit") is False


def test_interactive_launch_spec_uses_cli_specific_arguments(monkeypatch):
    monkeypatch.setattr("src.harness.terminal_launch.command_argv", lambda hid, **_: [f"/bin/{hid}"])
    monkeypatch.setattr("src.harness.hermes_pm.environment", lambda: {"HERMES_FLAG": "1"})

    dsh_argv, _ = interactive_launch_spec("deepseek_harness")
    assert dsh_argv == ["/bin/deepseek_harness", "--profile", "web"]

    openclaw_argv, _ = interactive_launch_spec("openclaw")
    assert openclaw_argv == ["/bin/openclaw", "chat"]

    hermes_argv, hermes_env = interactive_launch_spec("hermes_agent")
    assert hermes_argv == ["/bin/hermes_agent", "-m", "hermes_cli.main"]
    assert hermes_env["HERMES_FLAG"] == "1"

    ark_argv, _ = interactive_launch_spec("ark_cli")
    assert ark_argv == ["/bin/ark_cli", "+chat"]

    with pytest.raises(ValueError, match="non-interactive"):
        interactive_launch_spec("codex_acp")
    with pytest.raises(ValueError, match="non-interactive"):
        interactive_launch_spec("kit")


def test_launch_harness_terminal_spawns_new_console_on_windows(monkeypatch, tmp_path):
    spawned: list[tuple[list[str], dict]] = []

    class _FakeProc:
        pid = 43210

    def _fake_popen(argv, **kwargs):
        spawned.append((argv, kwargs))
        return _FakeProc()

    monkeypatch.setattr("src.harness.terminal_launch.os.name", "nt")
    monkeypatch.setattr("src.harness.terminal_launch.command_argv", lambda hid, **_: ["node.exe", "dsh.js"])
    monkeypatch.setattr("src.harness.terminal_launch.get_workspace_root", lambda: str(tmp_path))
    monkeypatch.setattr("src.harness.terminal_launch.subprocess.Popen", _fake_popen)
    monkeypatch.setattr("src.harness.terminal_launch.subprocess.CREATE_NEW_CONSOLE", 16, raising=False)

    result = launch_harness_terminal("deepseek_harness")
    assert result["kind"] == "terminal"
    assert result["pid"] == 43210
    assert result["cwd"] == str(tmp_path.resolve())
    assert spawned[0][0] == ["node.exe", "dsh.js", "--profile", "web"]
    assert spawned[0][1]["creationflags"] == 16


def test_dsh_plugin_manager_lists_and_toggles_bundles_atomically(monkeypatch, tmp_path):
    dsh_home = tmp_path / "dsh-home"
    node_modules = tmp_path / "node_modules"
    dsh_pkg = node_modules / "@deepseek-ai" / "dsh"
    (dsh_pkg / "lib").mkdir(parents=True)
    (dsh_pkg / "package.json").write_text(json.dumps({"name": "@deepseek-ai/dsh", "version": "0.2.2"}), encoding="utf-8")
    bin_js = dsh_pkg / "lib" / "bin.js"
    bin_js.write_text("", encoding="utf-8")

    # Optional bundle supported everywhere
    bundle_ok = node_modules / "@deepseek-ai" / "dsh-experimental-forge-bundle"
    (bundle_ok / "locale").mkdir(parents=True)
    (bundle_ok / "package.json").write_text(
        json.dumps({"name": "@deepseek-ai/dsh-experimental-forge-bundle", "version": "0.2.2"}),
        encoding="utf-8",
    )
    (bundle_ok / "locale" / "zh.json").write_text(
        json.dumps({"meta": {"title": "Forge 扩展", "description": "实验性 Forge 能力"}}),
        encoding="utf-8",
    )

    # Optional bundle restricted to unsupported platform
    bundle_other_os = node_modules / "@deepseek-ai" / "dsh-cua-bundle"
    bundle_other_os.mkdir(parents=True)
    other_platform = "darwin" if os.name == "nt" else "win32"
    (bundle_other_os / "package.json").write_text(
        json.dumps({
            "name": "@deepseek-ai/dsh-cua-bundle",
            "version": "0.2.2",
            "description": "CUA",
            "dsh": {"bundle": {"platforms": [other_platform]}},
        }),
        encoding="utf-8",
    )

    fake_meta = {
        "templates": {
            "acp": {"bundles": ["@deepseek-ai/dsh-base", "@deepseek-ai/dsh-acp-app"]},
            "web": {"bundles": ["@deepseek-ai/dsh-base", "@deepseek-ai/dsh-web-app"]},
        },
        "defaultBundles": ["@deepseek-ai/dsh-base"],
        "optionalBundles": [
            "@deepseek-ai/dsh-experimental-forge-bundle",
            "@deepseek-ai/dsh-cua-bundle",
        ],
        "onDemandBundles": ["@deepseek-ai/dsh-subagent-codex"],
        "hiddenBundles": ["@deepseek-ai/dsh-base", "@deepseek-ai/dsh-acp-app"],
        "officialOnDemandCatalog": [{
            "packageName": "@deepseek-ai/dsh-subagent-codex",
            "meta": {
                "title": {"zh": "Codex 子智能体", "en": "Codex subagent"},
                "description": {"zh": "委派任务给 Codex", "en": "Delegate to Codex"},
            },
        }],
    }
    monkeypatch.setattr(
        "src.harness.plugins.dsh_plugins.load_official_bundles_metadata",
        lambda _nm, _env: (fake_meta, []),
    )

    manager = DeepSeekHarnessPluginManager()
    env = {"DSH_HOME": str(dsh_home)}
    argv = ["node", str(bin_js)]

    catalog = manager.list_plugins(argv, env, profile="acp", locale="zh-CN")
    assert catalog.capabilities.active_profile == "acp"
    assert catalog.capabilities.profiles == ("acp", "web")
    by_id = {item.id: item for item in catalog.plugins}
    assert by_id["@deepseek-ai/dsh-experimental-forge-bundle"].name == "Forge 扩展"
    assert by_id["@deepseek-ai/dsh-experimental-forge-bundle"].enabled is False
    assert by_id["@deepseek-ai/dsh-cua-bundle"].supported_platform is False
    assert by_id["@deepseek-ai/dsh-subagent-codex"].installable is True
    assert by_id["@deepseek-ai/dsh-subagent-codex"].install_spec == "@deepseek-ai/dsh-subagent-codex@0.2.2"

    # Enable supported optional bundle
    res = manager.operate(argv, env, "enable", "@deepseek-ai/dsh-experimental-forge-bundle", profile="acp", locale="zh-CN")
    assert res.restart_required is True
    manifest = json.loads((dsh_home / "profiles" / "acp" / "package.json").read_text(encoding="utf-8"))
    assert "@deepseek-ai/dsh-experimental-forge-bundle" in manifest["dsh"]["profile"]["bundles"]
    assert {item.id: item for item in res.catalog.plugins}["@deepseek-ai/dsh-experimental-forge-bundle"].enabled is True

    # Reject enabling unsupported platform bundle
    with pytest.raises(ValueError, match="not supported on this platform"):
        manager.operate(argv, env, "enable", "@deepseek-ai/dsh-cua-bundle", profile="acp", locale="zh-CN")

    # Disable bundle
    res2 = manager.operate(argv, env, "disable", "@deepseek-ai/dsh-experimental-forge-bundle", profile="acp", locale="zh-CN")
    manifest2 = json.loads((dsh_home / "profiles" / "acp" / "package.json").read_text(encoding="utf-8"))
    assert "@deepseek-ai/dsh-experimental-forge-bundle" not in manifest2["dsh"]["profile"]["bundles"]
    assert {item.id: item for item in res2.catalog.plugins}["@deepseek-ai/dsh-experimental-forge-bundle"].enabled is False


def test_json_and_text_cli_plugin_managers_parse_real_formats(monkeypatch):
    def _mock_run(argv, *, env, cwd=None, timeout=120.0):
        joined = " ".join(argv)
        if "claude" in joined:
            return json.dumps({
                "installed": [{"id": "cc-plugin-agents-md@builtin", "displayName": "AGENTS.md", "enabled": True}],
                "available": [{"pluginId": "foo@market", "name": "foo", "marketplaceName": "market", "description": "Foo"}],
            }), ""
        if "mcode" in joined:
            return json.dumps({
                "installed": [],
                "available": [{"pluginId": "img@official", "displayName": "图片生成", "marketplaceName": "official", "installed": False, "enabled": False}],
            }), ""
        if "codex" in joined and "marketplace list" in joined:
            return "MARKETPLACE   ROOT\nopenai-bundled  /tmp/b\nopenai-curated  /tmp/c\n", ""
        if "codex" in joined and "openai-bundled" in joined:
            return json.dumps({
                "installed": [{"pluginId": "browser@openai-bundled", "name": "browser", "marketplaceName": "openai-bundled", "installed": True, "enabled": True}],
                "available": [],
            }), ""
        if "codex" in joined and "openai-curated" in joined:
            raise subprocess.TimeoutExpired(argv, 12.0)
        if "openclaw" in joined:
            return json.dumps({"plugins": [{"id": "a2a", "name": "A2A", "origin": "bundled", "enabled": False}]}), ""
        if "agy" in joined:
            return json.dumps([{"name": "google-antigravity-sdk", "enabled": True, "version": "0.0.4", "source": "official"}]), ""
        if "hermes" in joined:
            return json.dumps([{"name": "browser-use", "status": "enabled", "version": "1.0.0", "source": "bundled"}]), ""
        if "opencode" in joined:
            return "my-plugin 1.2.0\n", ""
        if "pi" in joined:
            return "User packages:\n  npm:pi-ext\n    /home/user/.pi/pi-ext\n", ""
        if "qwen" in joined:
            return "✓ demo-ext (0.1.0)\n  Path: /tmp/demo-ext\n  Enabled (user): true\n", ""
        raise AssertionError(f"Unexpected command: {argv}")

    monkeypatch.setattr("src.harness.plugins.marketplace_cli_plugins.run_plugin_command", _mock_run)
    monkeypatch.setattr("src.harness.plugins.runtime_cli_plugins.run_plugin_command", _mock_run)
    monkeypatch.setattr("src.harness.plugins.text_cli_plugins.run_plugin_command", _mock_run)

    claude_cat = ClaudePluginManager().list_plugins(["claude"], {})
    assert len(claude_cat.plugins) == 2
    assert claude_cat.plugins[0].removable is False

    mcode_cat = MiniMaxCodePluginManager().list_plugins(["mcode"], {})
    assert mcode_cat.plugins[0].id == "img@official" and mcode_cat.plugins[0].installable is True

    codex_cat = CodexPluginManager().list_plugins(["codex"], {})
    assert len(codex_cat.plugins) == 1
    assert codex_cat.plugins[0].id == "browser@openai-bundled"
    assert len(codex_cat.warnings) == 1 and "openai-curated" in codex_cat.warnings[0]

    oc_cat = OpenClawPluginManager().list_plugins(["openclaw"], {})
    assert oc_cat.plugins[0].id == "a2a" and oc_cat.plugins[0].enabled is False

    agy_cat = AntigravityPluginManager().list_plugins(["agy"], {})
    assert agy_cat.plugins[0].id == "google-antigravity-sdk"

    hermes_cat = HermesPluginManager().list_plugins(["hermes-py"], {})
    assert hermes_cat.plugins[0].id == "browser-use" and hermes_cat.plugins[0].enabled is True

    opencode_cat = OpenCodePluginManager().list_plugins(["opencode"], {})
    assert opencode_cat.plugins[0].id == "my-plugin" and opencode_cat.plugins[0].version == "1.2.0"

    pi_cat = PiPackagePluginManager().list_plugins(["pi"], {})
    assert pi_cat.plugins[0].id == "npm:pi-ext" and pi_cat.plugins[0].path == "/home/user/.pi/pi-ext"

    qwen_cat = QwenCodePluginManager().list_plugins(["qwen"], {})
    assert qwen_cat.plugins[0].id == "demo-ext" and qwen_cat.plugins[0].version == "0.1.0"


def test_harness_api_plugin_and_terminal_routes(monkeypatch):
    from src.web_backend.harness_api import HarnessApiDomain
    from fastapi import FastAPI

    app = FastAPI()
    domain = HarnessApiDomain(SimpleNamespace())
    monkeypatch.setattr("src.web_backend.harness_api.has_owner_access", lambda _req: True)
    monkeypatch.setattr(
        "src.web_backend.harness_api.list_harness_plugins",
        lambda hid, profile="", locale="": {"harness_id": hid, "supported": True, "capabilities": {}, "plugins": [], "warnings": []},
    )
    monkeypatch.setattr(
        "src.web_backend.harness_api.operate_harness_plugin",
        lambda hid, action, target, profile="", locale="": {
            "harness_id": hid, "action": action, "target": target, "output": "ok", "restart_required": True,
            "catalog": {"harness_id": hid, "supported": True, "capabilities": {}, "plugins": [], "warnings": []},
        },
    )
    monkeypatch.setattr(
        "src.web_backend.harness_api.launch_harness_terminal",
        lambda hid, cwd="", profile="": {"kind": "terminal", "harness_id": hid, "pid": 999, "command": "dsh --profile web", "cwd": "/work"},
    )

    app.get("/api/harnesses/{harness_id}/plugins")(domain.list_plugins)
    app.post("/api/harnesses/{harness_id}/plugins/operations")(domain.operate_plugin)
    app.post("/api/harnesses/{harness_id}/launch-terminal")(domain.launch_terminal)

    client = TestClient(app)
    assert client.get("/api/harnesses/deepseek_harness/plugins?profile=acp&locale=zh-CN").status_code == 200
    op_resp = client.post(
        "/api/harnesses/deepseek_harness/plugins/operations",
        json={"action": "enable", "target": "@deepseek-ai/dsh-experimental-forge-bundle", "profile": "acp"},
    )
    assert op_resp.status_code == 200
    assert op_resp.json()["action"] == "enable"

    launch_resp = client.post("/api/harnesses/deepseek_harness/launch-terminal", json={})
    assert launch_resp.status_code == 200
    assert launch_resp.json()["kind"] == "terminal"
    assert client.post("/api/harnesses/unknown_cli/launch-terminal", json={}).status_code == 404
