"""Account-bound discoveries reach the native ACP session and its actual provider request."""
import json
from pathlib import Path

import pytest

from src.config_loader import ConfigLoader
from src.harness.acp_controls import controls, initialize
from src.provider_auth.store import auth_root, save_account
from src.providers import create_agent
from tests.test_acp_agent_stdio import launched, text, workspace, write


def test_live_session_uses_new_account_model_without_changing_configured_models(workspace, tmp_path):
    root, params, seen, _ = workspace
    provider_file = root / "config/modelProvider.json"
    assert root == tmp_path and Path(auth_root()) == tmp_path / ".auth"
    assert Path(ConfigLoader().get_provider_config_path()) == provider_file
    account = save_account("openai", kind="api_key", identity="loopback",
                           credential={"apiKey": "loopback-only-key"})
    document = json.loads(provider_file.read_text(encoding="utf-8"))
    provider = document["providers"]["test"]
    del provider["apiKey"]
    provider.update(authMode="api_key", authProvider="openai", authAccountId=account.id)
    write(provider_file, document)
    original = provider_file.read_bytes()
    binding = ConfigLoader().get_provider_catalog(include_discovery_binding=True)["test"]["discovery_binding"]
    assert account.id in binding
    model = "gpt-6.3-astra"
    value = f"test/{model}"

    with launched(params) as (client, _):
        initialize(client)
        session = client.request("session/new", params)
        sid = {"sessionId": session["sessionId"]}
        initial = controls(session)["model"]
        assert initial["current"] == "test/second"
        assert value not in {opt["value"] for opt in initial["options"]}

        write(root / "config/ProviderLimit.json", {"providers": {"test": {
            "provider_id": "test", "type": "openai", "available_model_ids": ["first", model],
            "model_discovery": {
                "supported": True, "model_count": 2, "tested_at": "2026-12-14 00:20:07",
                "source": "api", "binding": binding, "status_code": 200,
                "endpoint": provider["baseUrl"] + "/models",
            },
        }}})

        # Re-query controls in the same session without changing its selected model.
        refreshed = client.request("session/set_config_option", {
            **sid, "configId": "model", "value": initial["current"],
        })
        options = controls(refreshed)["model"]
        assert options["current"] == initial["current"]
        assert [opt["value"] for opt in options["options"]] == ["test/first", "test/second", value]
        selected = client.request("session/set_config_option", {**sid, "configId": "model", "value": value})
        assert controls(selected)["model"]["current"] == value
        assert not seen
        result = client.request("session/prompt", {**sid, "prompt": [text("Test discovered model")]})
        assert result["stopReason"] == "end_turn"
        assert [request["model"] for request in seen] == [model]

    assert provider_file.read_bytes() == original
    with pytest.raises(ValueError, match="not allowed"):
        create_agent("test", model_id=model)
