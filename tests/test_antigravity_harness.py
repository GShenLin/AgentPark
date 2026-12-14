from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from nodes.antigravity_node import Node
from src.harness.adapters.antigravity import Adapter
from src.harness.adapters.antigravity_config import execution_options, RUNTIME_MODEL as DEFAULT_MODEL
from src.harness.config import load_cli_request
from src.harness.adapters.antigravity_events import AntigravityEvents
from src.harness.contracts import HarnessContext
from src.harness.events import HarnessEvents
from src.harness.memory_reset import clear_harness_memory


def context(tmp_path, **values):
    return HarnessContext(str(tmp_path / "config.json"), str(tmp_path), {"provider_id": "test-provider", "model": "selected-model", **values})


@pytest.fixture(autouse=True)
def provider_config(monkeypatch):
    monkeypatch.setattr("src.config_loader.ConfigLoader.get_provider_config", lambda self, key: {
        "id": key, "type": "openai", "supportmode": ["chat"], "model": "selected-model",
        "models": ["selected-model", "other"], "baseUrl": "http://localhost:9/v1", "apiKey": "unused"})


def test_shared_provider_schema_and_reset_preserve_workspace(tmp_path, monkeypatch):
    monkeypatch.setattr("nodes.antigravity_node.discover_antigravity_models",
                        lambda: [{"value": "test-model", "label": "Test"}])
    schema = Node().get_config_schema({"provider_id": "test-provider"})
    assert "provider_id" in schema and "model" in schema and "auth_mode" in schema
    assert schema["native_model"]["type"] == "select"
    assert schema["native_model"]["options"][0] == {"value": "", "label": "CLI 默认模型"}
    assert len(schema["native_model"]["options"]) > 1
    assert schema["native_model"]["visible_when"] == {"field": "auth_mode", "equals": "native"}
    request = load_cli_request("antigravity", context(tmp_path))
    assert request.binding.model_id == "selected-model"
    assert load_cli_request("antigravity", context(tmp_path, model="other")).state_dir == request.state_dir
    work = Path(request.cwd) / "keep.txt"
    work.write_text("user work", encoding="utf-8")
    clear_harness_memory(str(tmp_path), {"type_id": "antigravity_node"})
    assert not request.state_dir.exists() and work.read_text() == "user work"


@pytest.mark.parametrize("values", [
    {"provider_id": ""}, {"access_role": "nondeveloper"},
    {"working_path": "Z:/missing-harness-workspace"},
])
def test_invalid_request_never_launches(tmp_path, values):
    with pytest.raises(ValueError):
        load_cli_request("antigravity", context(tmp_path, **values))


def init_frame(model=DEFAULT_MODEL, conversation="session-one"):
    return {"event": "init", "conversation_id": conversation, "init": {"model": model}}


def step_frame(kind="agent_response", state="DONE", **fields):
    return {"event": "step_update", "step_update": {"conversation_id": "session-one",
        "step_index": 1, "step_type": kind, "state": state, **fields}}


def result_frame(**fields):
    return {"event": "result", "result": {"conversation_id": "session-one", "status": "SUCCESS",
            "response": "hello", **fields}}


def parser():
    output, saved = [], []
    value = AntigravityEvents(HarnessEvents("antigravity", "antigravity", output.append),
                             model=DEFAULT_MODEL, conversation="", on_init=saved.append)
    return value, output, saved


def feed(value, *frames):
    for frame in frames:
        value.handle(json.dumps(frame))


def test_stream_deltas_tool_error_and_headless_denial_are_not_success():
    value, output, saved = parser()
    tool = {"name": "write_to_file", "parameters": {"TargetFile": "proof.txt"}}
    feed(value, init_frame(), step_frame(text_delta="hello"),
         step_frame("tool", "ACTIVE", tool_name="write_to_file", tool_info=tool),
         step_frame("tool", "ERROR", tool_name="write_to_file", tool_info={**tool, "error": {"message": "denied"}}),
         result_frame(response="", denied_actions=[{"action": "write_file"}]))
    value.diagnostic("permission required")
    with pytest.raises(RuntimeError, match="permission required"):
        value.finish()
    assert saved == ["session-one"]
    assert [e["type"] for e in output] == ["node_message_delta", "node_assistant_message_committed", "tool_call_start", "tool_call_end"]
    assert output[-1]["status"] == "failed"


@pytest.mark.parametrize("frames,match", [
    ([init_frame("wrong-model")], "different model"),
    ([init_frame(), init_frame()], "Duplicate"),
    ([step_frame(text_delta="hello")], "matching initialized"),
    ([init_frame(), result_frame(conversation_id="another")], "matching initialized"),
    ([result_frame(status="ERROR", error="login required")], "login required"),
    ([init_frame(), step_frame(step_index=True)], "step_index"),
    ([init_frame(), step_frame(text_delta={})], "text_delta"),
    ([init_frame(), result_frame(), step_frame()], "frame after result"),
])
def test_protocol_drift_fails_explicitly(frames, match):
    value, _, _ = parser()
    with pytest.raises((ValueError, RuntimeError), match=match):
        feed(value, *frames)


def test_partial_output_and_interrupted_tools_do_not_complete():
    value, output, _ = parser()
    feed(value, init_frame(), step_frame("tool", "ACTIVE", tool_name="view_file",
                                        tool_info={"name": "view_file", "parameters": {}}))
    with pytest.raises(RuntimeError, match="without a successful"):
        value.finish()
    value.abort(TimeoutError("expired"))
    assert output[-1]["status"] == "failed" and not value.events.started


class FakeResidentAntigravity:
    instances = []

    def __init__(self, argv, **kwargs):
        self.argv, self.frames, self.closed, self.sent = argv, [init_frame()], False, []
        self.instances.append(self)

    def send(self, frame):
        self.sent.append(frame)
        self.frames.extend([step_frame(text_delta="hello"), result_frame()])

    def receive(self):
        return self.frames.pop(0)

    def set_cancel_source(self, cancel_source):
        pass

    def is_alive(self):
        return not self.closed

    def close(self):
        self.closed = True


def test_adapter_resumes_only_owned_id_and_stdin_supports_long_text(tmp_path, monkeypatch):
    FakeResidentAntigravity.instances = []
    monkeypatch.setattr("src.harness.adapters.resident.command_argv", lambda _: ["agy"])
    monkeypatch.setattr("src.harness.adapters.antigravity.JsonlProcess", FakeResidentAntigravity)
    adapter = Adapter()
    adapter.prepare(context(tmp_path))
    first = FakeResidentAntigravity.instances[0]
    assert not first.sent
    for _ in range(2):
        assert adapter.run("x" * 40000, context(tmp_path)).text == "hello"
    assert len(FakeResidentAntigravity.instances) == 1
    assert not first.closed
    assert all(frame["message"]["content"] == "x" * 40000 for frame in first.sent)
    assert "--continue" not in first.argv and "--dangerously-skip-permissions" not in first.argv
    adapter.close()
    assert adapter.run("again", context(tmp_path)).text == "hello"
    second = FakeResidentAntigravity.instances[1]
    assert second.argv[second.argv.index("--conversation") + 1] == "session-one"
    adapter.close()
    new_cwd = tmp_path / "different"
    new_cwd.mkdir()
    with pytest.raises(ValueError, match="working directory changed"):
        adapter.run("x", context(tmp_path, working_path=str(new_cwd)))
    assert len(FakeResidentAntigravity.instances) == 2


@pytest.mark.parametrize("enabled", [False, True])
def test_node_permission_choice_controls_process_and_overrides_stale_context(tmp_path, monkeypatch, enabled):
    (tmp_path / "config.json").write_text(json.dumps({"native_auto_approve": enabled}), encoding="utf-8")
    FakeResidentAntigravity.instances = []
    monkeypatch.setattr("src.harness.adapters.resident.command_argv", lambda _: ["agy"])
    monkeypatch.setattr("src.harness.adapters.antigravity.JsonlProcess", FakeResidentAntigravity)
    adapter = Adapter()
    assert adapter.run("hello", context(tmp_path, native_auto_approve=not enabled)).text == "hello"
    assert ("--dangerously-skip-permissions" in adapter.client.argv) is enabled
    adapter.close()
    assert json.loads((tmp_path / "config.json").read_text(encoding="utf-8")) == {"native_auto_approve": enabled}


def test_native_install_verifies_hash_before_replacing_binary(tmp_path, monkeypatch):
    from src.harness import antigravity_installation as install
    from src.providers.curl_types import CurlResponse
    old = install.binary(tmp_path)
    old.write_bytes(b"working version")
    monkeypatch.setattr(install, "release", lambda: {"version": "1.4.0", "url": "https://example.test/ag", "sha512": "0" * 128})
    monkeypatch.setattr(install.CurlHttpTransport, "request", lambda *a, **k: CurlResponse("bad", 200))
    with pytest.raises(ValueError, match="SHA512"):
        install.mutate(tmp_path, "install")
    assert old.read_bytes() == b"working version"
    monkeypatch.setattr(install, "release", lambda: {"version": "1.4.0", "url": "https://example.test/ag", "sha512": hashlib.sha512(b"new").hexdigest()})
    monkeypatch.setattr(install.CurlHttpTransport, "request", lambda *a, **k: CurlResponse("new", 200))
    monkeypatch.setattr(install, "version", lambda *a: "1.4.0")
    install.mutate(tmp_path, "install")
    assert old.read_bytes() == b"new"


def test_external_native_install_is_not_removed(tmp_path, monkeypatch):
    from src.harness import antigravity_installation as install
    monkeypatch.setattr(install.shutil, "which", lambda _: "C:/external/agy.exe")
    with pytest.raises(ValueError, match="owned by AgentPark"):
        install.mutate(tmp_path, "uninstall")
    with pytest.raises(ValueError, match="already installed externally"):
        install.mutate(tmp_path, "install")


@pytest.mark.parametrize("values", [{"native_mode": "invalid"}, {"native_auto_approve": "true"}, {"native_auto_approve": 1}])
def test_invalid_permissions(values, tmp_path):
    with pytest.raises(ValueError):
        execution_options(context(tmp_path, **values))


def test_antigravity_native_auth_strips_gateway_and_syncs_workspace_mcp(tmp_path, monkeypatch):
    FakeResidentAntigravity.instances = []
    captured_envs = []

    class CapturingFakeAntigravity(FakeResidentAntigravity):
        def __init__(self, argv, **kwargs):
            super().__init__(argv, **kwargs)
            captured_envs.append(dict(kwargs.get("env") or {}))

    monkeypatch.setenv("AGY_LLM_GATEWAY_URL", "http://stale-gateway.local")
    monkeypatch.setenv("AGY_LLM_GATEWAY_API_KEY", "stale-key")
    monkeypatch.setattr("src.harness.adapters.resident.command_argv", lambda _: ["agy"])
    monkeypatch.setattr("src.harness.adapters.antigravity.JsonlProcess", CapturingFakeAntigravity)

    existing_mcp = tmp_path / ".agents" / "mcp_config.json"
    existing_mcp.parent.mkdir(parents=True, exist_ok=True)
    existing_mcp.write_text(json.dumps({"mcpServers": {"custom": {"serverUrl": "http://127.0.0.1:9000/mcp"}}}), encoding="utf-8")

    adapter = Adapter()
    ctx = HarnessContext(
        str(tmp_path / "config.json"),
        str(tmp_path),
        {
            "auth_mode": "native",
            "native_model": "",
            "connect_agentpark_mcp": True,
            "working_path": str(tmp_path),
            "graph_id": "g1",
            "node_instance_id": "agy_1",
        },
    )
    assert adapter.run("use subscription", ctx).text == "hello"
    assert adapter.lease is None
    child_env = captured_envs[0]
    assert "AGY_LLM_GATEWAY_URL" not in child_env
    assert "AGY_LLM_GATEWAY_API_KEY" not in child_env
    assert child_env.get("AGY_CLI_DISABLE_AUTO_UPDATE") == "1"
    assert "--model" not in CapturingFakeAntigravity.instances[0].argv

    saved_mcp = json.loads(existing_mcp.read_text(encoding="utf-8"))
    assert "custom" in saved_mcp["mcpServers"]
    assert "agentpark" in saved_mcp["mcpServers"]
    adapter.close()
    assert adapter.run("again", ctx).text == "hello"

    # Disabling connect_agentpark_mcp cleans only the agentpark entry and preserves custom entries.
    adapter.close()
    ctx_off = HarnessContext(
        str(tmp_path / "config.json"),
        str(tmp_path),
        {"auth_mode": "native", "connect_agentpark_mcp": False, "working_path": str(tmp_path)},
    )
    assert adapter.run("off", ctx_off).text == "hello"
    saved_after = json.loads(existing_mcp.read_text(encoding="utf-8"))
    assert "custom" in saved_after["mcpServers"]
    assert "agentpark" not in saved_after["mcpServers"]
    adapter.close()


def test_antigravity_native_model_discovery_and_cache(monkeypatch, tmp_path):
    from src.harness.adapters import antigravity_models as models_mod

    models_mod.clear_antigravity_models_cache()
    parsed_text = models_mod.parse_antigravity_models_output(
        "\x1b[1mMODEL                   LABEL\x1b[0m\n"
        "-----------------------------------\n"
        "* gemini-4-neon-high    Gemini 4 Neon (High)\n"
        "  gemini-4-hydrogen-low Gemini 4 Hydrogen (Low)\n"
        "  orchestrator          Orchestrator\n"
    )
    assert [item["value"] for item in parsed_text] == [
        "gemini-4-neon-high",
        "gemini-4-hydrogen-low",
        "orchestrator",
    ]
    assert parsed_text[0]["label"] == "Gemini 4 Neon (High) (gemini-4-neon-high)"

    parsed_json = models_mod.parse_antigravity_models_output(
        json.dumps({"models": [{"id": "gemini-4-carbon-medium", "displayName": "Gemini 4 Carbon"}]})
    )
    assert parsed_json == [{"value": "gemini-4-carbon-medium", "label": "Gemini 4 Carbon (gemini-4-carbon-medium)"}]

    captured_calls = []
    monkeypatch.setenv("LC_ALL", "zh_CN.UTF-8")
    monkeypatch.setenv("AGY_LLM_GATEWAY_URL", "http://stale-gateway.local")
    monkeypatch.setenv("AGY_LLM_GATEWAY_API_KEY", "stale-secret")
    exe = tmp_path / "agy"
    exe.touch()
    monkeypatch.setattr(models_mod, "antigravity_command", lambda _root: [str(exe)])

    def fake_run_process(argv, *, cwd, env, timeout):
        captured_calls.append((argv, env))
        return "* gemini-4-neon-medium   Gemini 4 Neon (Medium)\n"

    monkeypatch.setattr(models_mod, "run_process", fake_run_process)
    opts = Node().get_config_schema({"native_model": "custom-preview-model"})["native_model"]["options"]
    assert [item["value"] for item in opts] == ["", "gemini-4-neon-medium", "custom-preview-model"]
    assert "AGY_LLM_GATEWAY_URL" not in captured_calls[0][1]
    assert "AGY_LLM_GATEWAY_API_KEY" not in captured_calls[0][1]
    assert captured_calls[0][0][-1] == "models"
    assert captured_calls[0][1]["LC_ALL"] == "zh_CN.UTF-8"

    # Cached response avoids re-spawning CLI until cache cleared.
    models_mod.discover_antigravity_models()
    assert len(captured_calls) == 1
    models_mod.clear_antigravity_models_cache()
    models_mod.discover_antigravity_models()
    assert len(captured_calls) == 2


@pytest.mark.parametrize("first_result,reason", [(RuntimeError("login required"), "login required"),
                                                ("", "未返回可识别的模型列表")])
def test_native_model_discovery_retries_after_error(tmp_path, monkeypatch, first_result, reason):
    from src.harness.adapters import antigravity_models as models_mod

    exe = tmp_path / "agy"
    exe.touch()
    monkeypatch.setattr(models_mod, "antigravity_command", lambda _: [str(exe)])
    results = iter([first_result, "new-model\tNew Model\n"])

    def run(*args, **kwargs):
        result = next(results)
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(models_mod, "run_process", run)
    node = Node()
    field = node.get_config_schema({"native_model": "saved"})["native_model"]
    assert reason in field["description"]
    assert [item["value"] for item in field["options"]] == ["", "saved"]
    field = node.get_config_schema()["native_model"]
    assert [item["value"] for item in field["options"]] == ["", "new-model"]
    assert reason not in field["description"]
