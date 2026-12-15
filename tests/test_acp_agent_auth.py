"""ACP v1 terminal authentication handshake and interactive setup tests."""
from __future__ import annotations

import io
import json
from pathlib import Path
import subprocess
import sys

import pytest

from src.acp_agent.auth import (
    AUTH_REQUIRED_CODE,
    PROVIDER_PRESETS,
    TERMINAL_AUTH_METHOD_ID,
    resolve_acp_workspace_root,
    run_terminal_setup,
    save_provider_entry,
)
from src.acp_agent.configuration import Configuration, native_defaults
from src.acp_agent.server import AgentServer


def _frames(output: io.BytesIO) -> list[dict]:
    return [json.loads(line) for line in output.getvalue().splitlines()]


def test_initialize_advertises_terminal_auth_method():
    output = io.BytesIO()
    server = AgentServer(output, graph_id="default")
    result = server.dispatch(1, "initialize", {
        "protocolVersion": 1,
        "clientCapabilities": {
            "terminal": True,
            "fs": {"readTextFile": True, "writeTextFile": True},
            "_meta": {"terminal_output": True, "terminal-auth": True},
        },
    })
    methods = result["authMethods"]
    assert len(methods) == 1
    method = methods[0]
    assert method["id"] == TERMINAL_AUTH_METHOD_ID
    assert method["type"] == "terminal"
    assert method["args"] == ["--setup"]
    meta = method["_meta"]["terminal-auth"]
    assert meta["command"] == sys.executable
    assert "--setup" in meta["args"]


def test_unconfigured_workspace_returns_auth_required_then_succeeds_after_setup(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTPARK_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("AGENTPARK_CONFIG_PATH", str(tmp_path / "config/modelProvider.json"))

    output = io.BytesIO()
    server = AgentServer(output, graph_id="default")
    server.serve(io.BytesIO(
        json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": 1}}).encode()
        + b"\n"
        + json.dumps({
            "jsonrpc": "2.0",
            "id": 2,
            "method": "session/new",
            "params": {"cwd": str(tmp_path), "mcpServers": []},
        }).encode()
        + b"\n"
        + json.dumps({
            "jsonrpc": "2.0",
            "id": 3,
            "method": "authenticate",
            "params": {"methodId": TERMINAL_AUTH_METHOD_ID},
        }).encode()
        + b"\n"
    ))
    replies = _frames(output)
    assert replies[0]["result"]["authMethods"][0]["type"] == "terminal"
    assert replies[1]["error"]["code"] == AUTH_REQUIRED_CODE
    assert replies[1]["error"]["data"]["authMethods"][0]["id"] == TERMINAL_AUTH_METHOD_ID
    assert replies[2]["error"]["code"] == -32602

    answers = iter(["1", "my-openai", "https://api.openai.com/v1", "gpt-5.4"])
    buf = io.StringIO()
    exit_code = run_terminal_setup(
        tmp_path,
        input_fn=lambda _: next(answers),
        secret_fn=lambda _: "sk-test-secret-value",
        output=buf,
    )
    assert exit_code == 0, buf.getvalue()

    aliases = json.loads((tmp_path / ".auth/api-keys/aliases.json").read_text(encoding="utf-8"))
    assert aliases["acp-my-openai"] == "sk-test-secret-value"
    providers = json.loads((tmp_path / "config/modelProvider.json").read_text(encoding="utf-8"))["providers"]
    assert providers["my-openai"]["apiKey"] == "acp-my-openai"
    assert "sk-test-secret-value" not in (tmp_path / "config/modelProvider.json").read_text(encoding="utf-8")

    output2 = io.BytesIO()
    server2 = AgentServer(output2, graph_id="default")
    server2.dispatch(1, "initialize", {"protocolVersion": 1})
    opened = server2.dispatch(2, "session/new", {"cwd": str(tmp_path), "mcpServers": []})
    assert opened["sessionId"]
    model_option = next(item for item in opened["configOptions"] if item["id"] == "model")
    assert model_option["currentValue"] == "my-openai/gpt-5.4"


def test_empty_provider_catalog_returns_auth_required(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTPARK_WORKSPACE_ROOT", str(tmp_path))
    config_path = tmp_path / "config/modelProvider.json"
    config_path.parent.mkdir(parents=True)
    config_path.write_text(json.dumps({"providers": {}}), encoding="utf-8")
    monkeypatch.setenv("AGENTPARK_CONFIG_PATH", str(config_path))

    output = io.BytesIO()
    server = AgentServer(output, graph_id="default")
    server.serve(io.BytesIO(
        json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": 1}}).encode()
        + b"\n"
        + json.dumps({
            "jsonrpc": "2.0",
            "id": 2,
            "method": "session/new",
            "params": {"cwd": str(tmp_path), "mcpServers": []},
        }).encode()
        + b"\n"
    ))
    replies = _frames(output)
    assert replies[1]["error"]["code"] == AUTH_REQUIRED_CODE


def test_standalone_binary_defaults_workspace_root_under_home(tmp_path, monkeypatch):
    fake_install = tmp_path / "install"
    fake_install.mkdir()
    fake_exe = fake_install / ("agentpark-acp.exe" if sys.platform == "win32" else "agentpark-acp")
    fake_exe.write_bytes(b"")
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.delenv("AGENTPARK_WORKSPACE_ROOT", raising=False)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(fake_exe))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    assert resolve_acp_workspace_root() == (fake_home / ".agentpark").resolve()


def test_stdio_entrypoint_handles_setup_and_initialize(tmp_path):
    root = Path(__file__).resolve().parents[1]
    script = root / "scripts" / "agentpark_acp.py"
    env = {"PATH": subprocess.os.environ.get("PATH", ""), "SYSTEMROOT": subprocess.os.environ.get("SYSTEMROOT", "")}
    init_req = json.dumps({
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": 1,
            "clientInfo": {"name": "ACP Registry Validator", "version": "1.0.0"},
            "clientCapabilities": {"terminal": True, "fs": {"readTextFile": True, "writeTextFile": True}},
        },
    }) + "\n"
    proc = subprocess.run(
        [sys.executable, "-I", "-u", str(script), "--workspace-root", str(tmp_path)],
        cwd=tmp_path,
        input=init_req.encode("utf-8"),
        capture_output=True,
        env=env,
        timeout=20,
    )
    assert proc.returncode == 0, proc.stderr.decode("utf-8", errors="replace")
    response = json.loads(proc.stdout.decode("utf-8").splitlines()[0])
    assert response["result"]["protocolVersion"] == 1
    assert response["result"]["authMethods"][0]["type"] == "terminal"


@pytest.mark.parametrize("preset", PROVIDER_PRESETS, ids=lambda p: p.key)
def test_every_setup_preset_produces_valid_provider_catalog(tmp_path, monkeypatch, preset):
    monkeypatch.setenv("AGENTPARK_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("AGENTPARK_CONFIG_PATH", str(tmp_path / "config/modelProvider.json"))
    save_provider_entry(
        tmp_path,
        provider_id=preset.key,
        provider_type=preset.provider_type,
        base_url=preset.base_url or "https://api.example.com/v1",
        model=preset.default_model or "custom-model",
        api_key="sk-test",
        responses_api=preset.responses_api,
    )
    config = Configuration(native_defaults())
    state = config.initial()
    assert state["model"].startswith(f"{preset.key}/")
