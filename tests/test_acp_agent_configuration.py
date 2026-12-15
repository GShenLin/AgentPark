import json

import pytest

from src.acp_agent.configuration import Configuration, native_defaults
from src.harness.acp_controls import controls
from src.provider_models import account_discovery_binding, resolve_provider_model, use_discovered_model


def _write(path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")


@pytest.fixture
def workspace(monkeypatch, tmp_path):
    monkeypatch.setenv("AGENTPARK_WORKSPACE_ROOT", str(tmp_path))
    path = tmp_path / "config/modelProvider.json"
    monkeypatch.setenv("AGENTPARK_CONFIG_PATH", str(path))
    _write(path, {"providers": {
        "test": {"type": "openai", "supportmode": ["chat"], "models": ["tiny", "vendor/big"],
                 "apiKey": "key-alias", "responsesApi": True, "responsesReplayReasoningItems": False},
        "a/b": {"type": "gemini", "supportmode": ["chat"], "model": "tiny"},
        "a": {"type": "openai", "supportmode": ["chat"], "model": "b/tiny"},
        "images": {"type": "openai", "supportmode": ["image_generation"], "model": "painting"},
        "moon": {"type": "kimi", "supportmode": ["chat"], "models": ["kimi-k3", "kimi-k2.7-code"]},
    }})
    _write(tmp_path / "config/agent-creation-defaults.local.json", {
        "provider_id": "test", "thinking": "enabled", "instruction": "personal instruction",
        "system_prompt": "private prompt", "tools": ["file_read_tools"], "skills": ["example"],
        "mcp_servers": ["notes"], "knowledge_ids": ["notes"], "plugins": ["sample"],
        "working_path": "ignore-me", "voice_model": "voice-only",
    })
    return tmp_path


def resolve(config, state, workspace):
    return config.resolve(state, graph_id="project", session_id="abc", cwd=str(workspace))


def test_standalone_agent_copies_chat_defaults_with_no_canvas_node(workspace):
    c = Configuration(native_defaults())
    initial = c.initial()
    options = controls(c.describe(initial))
    assert list(options)[:2] == ["model", "mode"]
    assert "agent" not in options and "agent" not in initial
    assert initial["model"] == "test/tiny"
    assert initial["thinking"] == "enabled"
    assert options["reasoning_effort"]["category"] == "thought_level"
    state = c.change(initial, "model", "test/vendor/big")
    state = c.change(state, "mode", "plan")
    state = c.change(state, "reasoning_effort", "max")
    state = c.change(state, "web_search", "enabled")
    saved = json.dumps({"state": state, "description": c.describe(state)})
    assert all(secret not in saved for secret in ("private", "key-alias", "personal instruction"))
    config = resolve(c, json.loads(saved)["state"], workspace)
    assert config["node_id"] == "acp-abc" and config["type_id"] == "agent_node"
    assert config["working_path"] == str(workspace) and config["graph_id"] == "project"
    assert config["provider_id"] == "test" and config["model"] == "vendor/big"
    assert config["system_prompt"] == "private prompt" and config["instruction"] == "personal instruction"
    assert config["skills"] == ["example"] and config["tools"] == ["file_read_tools"]
    assert config["mcp_servers"] == ["notes"] and config["knowledge_ids"] == ["notes"]
    assert config["plugins"] == ["sample"] and "voice_model" not in config
    assert config["reasoning_summary"] == "" and config["reasoning_effort"] == "max"
    assert config["web_search"] == "enabled" and config["collaboration_mode"] == "plan"
    assert "apiKey" not in config and "runtime_events" not in config
    assert not (workspace / "memories/project").exists()


def test_agent_never_reads_or_advertises_canvas_configurations(workspace):
    bad = workspace / "memories/default/Broken/config.json"
    bad.parent.mkdir(parents=True)
    bad.write_text("{", encoding="utf-8")
    _write(workspace / "memories/default/Reviewer/config.json", {
        "type_id": "agent_node", "node_id": "reviewer", "DisplayName": "Private Reviewer",
        "provider_id": "test", "model": "vendor/big", "system_prompt": "DO_NOT_COPY",
    })
    c = Configuration(native_defaults())
    state = c.initial()
    assert "Private Reviewer" not in json.dumps(c.describe(state))
    assert "DO_NOT_COPY" not in json.dumps(resolve(c, state, workspace))
    for value in ["new", "node:reviewer"]:
        with pytest.raises(ValueError):
            c.change(state, "agent", value)
        with pytest.raises(ValueError):
            c.selected({"agent": value})
        with pytest.raises(ValueError):
            resolve(c, {**state, "agent": value}, workspace)
    with pytest.raises(ValueError):
        resolve(c, {**state, "instruction": "injected"}, workspace)


def test_project_id_scopes_history_only(workspace):
    from src.acp_agent.sessions import Sessions

    for name in ("../default", "", "bad/name"):
        with pytest.raises(ValueError):
            Sessions(name, False)
    sessions = Sessions("project", False)
    defaults = native_defaults()
    sessions.create(str(workspace), defaults, Configuration(defaults).initial(), ())
    assert len(sessions.page(None, None)["sessions"]) == 1
    assert not Sessions("other", False).page(None, None)["sessions"]


def test_provider_model_pair_and_features_follow_the_live_allowlist(workspace):
    c = Configuration(native_defaults())
    state = c.initial()
    options = controls(c.describe(state))
    assert not any("painting" in item["label"] for item in options["model"]["options"])
    gemini = c.change(state, "model", "a%2Fb/tiny")
    assert set(controls(c.describe(gemini))) == {"mode", "model"}
    config = resolve(c, gemini, workspace)
    assert config["provider_id"] == "a/b" and config["model"] == "tiny"
    assert "reasoning_effort" not in config
    chat = c.change(gemini, "model", "a/b/tiny")
    assert chat["reasoning_effort"] == "high" and "web_search" not in chat
    assert "auto" not in {item["value"] for item in controls(c.describe(chat))["thinking"]["options"]}
    k3 = c.change(chat, "model", "moon/kimi-k3")
    assert k3["reasoning_effort"] == "max" and "thinking" not in k3
    k2 = c.change(k3, "model", "moon/kimi-k2.7-code")
    assert k2["thinking"] == "enabled" and "reasoning_effort" not in k2
    for key, value in (("mode", "other"), ("mode", False), ("thinking", "auto"), ("model", "test/missing"),
                       ("agent", "node:external"), ("web_search", True), ("reasoning_effort", "invalid")):
        with pytest.raises(ValueError):
            c.change(state, key, value)
    _write(workspace / "config/modelProvider.json", {
        "providers": {"test": {"type": "openai", "supportmode": ["chat"], "model": "replacement"}},
    })
    with pytest.raises(ValueError, match="not available"):
        resolve(Configuration(native_defaults()), state, workspace)


def test_unbound_defaults_offer_explicit_selection_without_sending_to_an_arbitrary_provider(workspace):
    path = workspace / "config/agent-creation-defaults.local.json"
    _write(path, {"thinking": "enabled"})
    c = Configuration(native_defaults())
    state = c.initial()
    assert controls(c.describe(state))["model"]["current"] == "unbound"
    with pytest.raises(ValueError, match="Select a chat model"):
        resolve(c, state, workspace)
    selected = c.change(state, "model", "test/tiny")
    assert selected["thinking"] == "enabled"
    assert resolve(c, selected, workspace)["provider_id"] == "test"
    _write(path, {"provider_id": "unknown"})
    with pytest.raises(ValueError, match="unknown"):
        Configuration(native_defaults()).initial()
    _write(path, {"provider_id": "test", "model": "unknown"})
    with pytest.raises(ValueError, match="not allowed"):
        Configuration(native_defaults()).initial()
    _write(workspace / "config/modelProvider.json", {"providers": {}})
    with pytest.raises(ValueError, match="chat provider"):
        Configuration(native_defaults()).initial()


def test_saved_selection_rebinds_in_dependency_order_with_one_catalog(workspace, monkeypatch):
    from src.config_loader import ConfigLoader

    c = Configuration(native_defaults())
    original = c.initial()
    calls = []
    read_catalog = ConfigLoader.get_provider_catalog

    def count_reads(loader, *, include_discovery_binding=False):
        calls.append(loader)
        return read_catalog(loader, include_discovery_binding=include_discovery_binding)

    monkeypatch.setattr(ConfigLoader, "get_provider_catalog", count_reads)
    c = Configuration(native_defaults())
    selection = {"reasoning_effort": "max", "mode": "default", "model": "moon/kimi-k3"}
    current = c.selected(selection)
    assert len(calls) == 1
    assert all(current[key] == value for key, value in selection.items())
    assert "thinking" not in current
    assert c.selected({}) == original
    assert c.selected({"mode": "plan"}) == {**original, "mode": "plan"}
    for invalid in ([], {"apiKey": "no"}, {"model": "a%2Fb/tiny", "thinking": "enabled"},
                    {"model": "removed"}, {"mode": True}, {"agent": "node:external"}):
        with pytest.raises(ValueError):
            c.selected(invalid)


def test_account_models_follow_provider_tests_without_leaking_between_accounts_or_turns(workspace):
    path = workspace / "config/modelProvider.json"
    snapshot = workspace / "config/ProviderLimit.json"
    provider = {"type": "openai", "authMode": "codex", "authProvider": "openai",
                "authAccountId": "account-a", "models": ["configured", "overlap"], "supportmode": ["chat"]}
    providers = {"test": provider, "images": {**provider, "supportmode": ["image_generation"]},
                 "second": {**provider, "authAccountId": "account-b"}}
    _write(path, {"providers": providers})
    fresh = "gpt-6.3-astra"
    qualified = f"test/{fresh}"
    stamp = "2026-12-14 03:43:41"
    discovery = {"supported": True, "source": "codex", "model_count": 2, "tested_at": stamp,
                 "binding": account_discovery_binding(provider),
                 "endpoint": "https://chatgpt.com/backend-api/codex/models?client_version=0.177.4"}
    entry = {"model_discovery": discovery, "available_model_ids": [fresh, "overlap", "manual-extra"],
             "manual_model_ids": ["manual-extra"]}
    _write(snapshot, {"providers": {pid: entry for pid in providers}})
    config = Configuration({})
    assert list(config.models) == [
        "test/configured", "test/overlap", qualified, "second/configured", "second/overlap",
    ]
    state = config.selected({"model": qualified})
    assert resolve(config, state, workspace)["model"] == fresh
    assert "account-a" not in json.dumps(config.describe(state))
    assert "account-a" not in json.dumps(resolve(config, state, workspace))

    runtime = {**provider, "id": "test"}
    with use_discovered_model(config.discovered[qualified]):
        assert resolve_provider_model(runtime, fresh) == fresh
        for other in ({**runtime, "authAccountId": "account-b"}, {**runtime, "id": "second"}):
            with pytest.raises(ValueError, match="not allowed"):
                resolve_provider_model(other, fresh)
        with pytest.raises(ValueError, match="not allowed"):
            resolve_provider_model(runtime, "manual-extra")
    with pytest.raises(ValueError, match="not allowed"):
        resolve_provider_model(runtime, fresh)

    discovery.update(supported=False, model_count=0, last_success_count=2, last_success_at=stamp)
    _write(snapshot, {"providers": {"test": entry}})
    assert qualified in Configuration({}).models
    _write(path, {"providers": {"test": providers["second"]}})
    assert qualified not in Configuration({}).models
    with pytest.raises(ValueError, match="not available"):
        resolve(Configuration({}), state, workspace)

    _write(path, {"providers": providers})
    discovery.update(supported=True, model_count=1)
    entry["available_model_ids"] = ["newer"]
    _write(snapshot, {"providers": {"test": entry}})
    latest = Configuration({})
    assert qualified not in latest.models and "test/newer" in latest.models
    assert "test/configured" in latest.models
