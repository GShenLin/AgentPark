import json
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from src import workspace_settings
from src.node_storage.node_config_service import node_config_service
from src.web_backend.settings_api import SettingsApiDomain
from src.work_alert_settings import (
    normalize_node_completion_popup,
    normalize_work_alert_settings,
    read_work_alert_settings,
    resolve_completion_popup_enabled,
)


@pytest.fixture
def defaults(monkeypatch, tmp_path):
    monkeypatch.delenv("AGENTPARK_CONFIG_PATH", raising=False)
    monkeypatch.setattr(workspace_settings, "get_workspace_root", lambda: str(tmp_path))
    return SettingsApiDomain(SimpleNamespace())


def test_existing_configuration_defaults_to_a_tone_and_popup_on_every_completion(defaults):
    assert read_work_alert_settings() == {"completionSound": "always", "completionPopup": True}
    defaults.update_settings_section("defaults", {"content": json.dumps({"server": {"port": 8788}})})
    assert read_work_alert_settings() == {"completionSound": "always", "completionPopup": True}


@pytest.mark.parametrize("mode", ["mute", "unfocused", "always"])
def test_completion_audio_modes_save_and_apply_to_subsequent_reads(defaults, mode):
    data = {"notifications": {"completionSound": mode}, "server": {"port": 8788}}
    result = defaults.update_settings_section("defaults", {"content": json.dumps(data)})
    assert result["data"] == data
    assert defaults.get_settings_section("defaults")["data"] == data
    assert read_work_alert_settings() == {"completionSound": mode, "completionPopup": True}


@pytest.mark.parametrize("enabled", [True, False])
def test_completion_popup_setting_saves_and_applies_to_subsequent_reads(defaults, enabled):
    data = {"notifications": {"completionPopup": enabled}, "server": {"port": 8788}}
    result = defaults.update_settings_section("defaults", {"content": json.dumps(data)})
    assert result["data"] == data
    assert defaults.get_settings_section("defaults")["data"] == data
    assert read_work_alert_settings() == {"completionSound": "always", "completionPopup": enabled}


@pytest.mark.parametrize("value", [
    [], "mute", True, {"completionSound": "other"},
    {"completionSound": None}, {"completionSound": 1},
    {"completionPopup": "false"}, {"completionPopup": None}, {"completionPopup": 0}, {"completionPopup": 1},
])
def test_invalid_alert_preferences_do_not_replace_saved_defaults(defaults, value):
    saved = {"notifications": {"completionSound": "mute", "completionPopup": False}}
    defaults.update_settings_section("defaults", {"content": json.dumps(saved)})
    with pytest.raises(HTTPException) as error:
        defaults.update_settings_section("defaults", {"content": json.dumps({"notifications": value})})
    assert error.value.status_code == 400
    assert "notifications" in error.value.detail
    assert read_work_alert_settings() == {"completionSound": "mute", "completionPopup": False}


def test_an_empty_notification_section_uses_the_new_default():
    assert normalize_work_alert_settings({}) == {"completionSound": "always", "completionPopup": True}


@pytest.mark.parametrize(
    "global_enabled,node_value,expected",
    [
        (True, None, True),
        (False, None, False),
        (True, "inherit", True),
        (False, "inherit", False),
        (True, "disabled", False),
        (False, "disabled", False),
        (True, "enabled", True),
        (False, "enabled", True),
    ],
)
def test_per_node_completion_popup_overrides_global_default(global_enabled, node_value, expected):
    cfg = {} if node_value is None else {"completion_popup": node_value}
    settings = {"completionSound": "always", "completionPopup": global_enabled}
    assert resolve_completion_popup_enabled(cfg, settings=settings) is expected


@pytest.mark.parametrize("bad_value", [True, False, "", "off", "always", 0, 1, []])
def test_invalid_node_completion_popup_is_rejected(bad_value):
    with pytest.raises(ValueError, match="completion_popup"):
        normalize_node_completion_popup(bad_value)


def test_agent_acp_and_harness_nodes_expose_completion_popup_setting():
    from nodes.acp_agent_node import Node as AcpNode
    from nodes.agent_node import Node as AgentNode
    from nodes.base_node import BaseNode
    from nodes.claude_node import Node as ClaudeNode
    from nodes.codex_node import Node as CodexNode

    for node_cls in (BaseNode, AgentNode, AcpNode, CodexNode, ClaudeNode):
        node = node_cls()
        defaults = node.get_config_defaults()
        schema = node.get_config_schema({})
        assert defaults["completion_popup"] == "inherit", node_cls.__name__
        field = schema["completion_popup"]
        assert field["type"] == "select"
        assert field["default"] == "inherit"
        assert [option["value"] for option in field["options"]] == ["inherit", "enabled", "disabled"]


def test_acp_node_config_update_persists_and_validates_completion_popup(tmp_path):
    config_path = tmp_path / "config.json"
    node_config_service.create_or_replace(
        str(config_path),
        {"schemaVersion": 2, "node_id": "ACP Agent", "type_id": "acp_agent_node", "graph_id": "default"},
    )
    updated = node_config_service.apply_webui_payload(str(config_path), {"fields": {"completion_popup": "disabled"}})
    assert updated.after["completion_popup"] == "disabled"
    assert node_config_service.read_persistent_strict(str(config_path))["completion_popup"] == "disabled"

    with pytest.raises(ValueError, match="completion_popup"):
        node_config_service.apply_webui_payload(str(config_path), {"fields": {"completion_popup": "invalid"}})
    assert node_config_service.read_persistent_strict(str(config_path))["completion_popup"] == "disabled"


@pytest.mark.parametrize(
    "global_popup,node_popup,expected_popup",
    [(True, "disabled", False), (False, "enabled", True), (False, "inherit", False)],
)
def test_acp_node_persisted_alert_respects_per_node_override(
    defaults, tmp_path, monkeypatch, global_popup, node_popup, expected_popup
):
    import threading
    from src.message_protocol import build_text_envelope
    import src.web_backend.graph_node_execution as graph_node_execution
    from tests.test_runtime_events import _GraphExecutionHost, _write_graph_node

    defaults.update_settings_section(
        "defaults", {"content": json.dumps({"notifications": {"completionPopup": global_popup}})}
    )
    node_dir = _write_graph_node(
        tmp_path,
        "Test",
        "ACP Agent",
        extra={"type_id": "acp_agent_node", "completion_popup": node_popup},
    )
    config_path = node_dir / "config.json"

    def fake_run(_nodes_dir, _type_id, _pending_message, _context, *, persist_input):
        return {"message": build_text_envelope("acp done", role="assistant"), "routes": []}

    monkeypatch.setattr(graph_node_execution, "_run_node_logic_with_routes", fake_run)
    host = _GraphExecutionHost(tmp_path)
    graph_node_execution.GraphNodeExecution(host)._run_single_node_iteration(
        safe_graph_id="Test",
        entry="ACP Agent",
        cfg={},
        config_path=str(config_path),
        pending_item={},
        outgoing={},
        nodes_dir=str(tmp_path),
        wake_event=threading.Event(),
    )
    alert = next(item for item in host.graph_events if item["event"] == "work_persisted_alert")
    assert alert["node_type_id"] == "acp_agent_node"
    assert alert["completion_popup_enabled"] is expected_popup
