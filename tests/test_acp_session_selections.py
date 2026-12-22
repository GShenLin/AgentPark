"""Regression tests for ACP session control selections vs node config updates."""
from __future__ import annotations

import json
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.harness.acp_session_state import AcpSessionState, load_session_meta
from src.harness.adapters import acp_agent
from src.harness.config import load_cli_request
from src.harness.contracts import HarnessContext
from src.harness.process_manager import HarnessProcesses
from src.node_storage import node_session_store
from src.web_backend.acp_session_api import AcpSessionApiDomain


def _codex_options(*, model: str = "gpt-6.3-astra", fast_mode: str = "fast", include_effort: bool = True) -> list[dict]:
    fast_choices = [{"value": "off", "name": "Standard"}, {"value": "fast", "name": "Fast"}]
    if model == "gpt-6.2-sol":
        fast_choices.append({"value": "ultrafast", "name": "Ultrafast"})
    items = [
        {
            "id": "model",
            "name": "Model",
            "type": "select",
            "currentValue": model,
            "options": [
                {"value": "gpt-6.3-astra", "name": "6.3 Astra"},
                {"value": "gpt-6.2-sol", "name": "6.2 Sol"},
            ],
        },
        {
            "id": "fast-mode",
            "name": "Speed",
            "type": "select",
            "currentValue": fast_mode,
            "options": fast_choices,
        },
    ]
    if include_effort:
        items.append({
            "id": "reasoning_effort",
            "name": "Reasoning effort",
            "type": "select",
            "currentValue": "low",
            "options": [{"value": "low", "name": "Low"}, {"value": "high", "name": "High"}],
        })
    return items


class _FakeCodexClient:
    def __init__(self, *, state: dict, calls: list[tuple[str, dict]]):
        self.state = state
        self.calls = calls
        self.on_update = None

    def request(self, method: str, params: dict) -> dict:
        self.calls.append((method, params))
        if method == "initialize":
            return {
                "protocolVersion": 1,
                "agentCapabilities": {"sessionCapabilities": {"resume": {}}},
            }
        if method in ("session/new", "session/resume"):
            return {
                "sessionId": params.get("sessionId", "sid-codex-1"),
                "configOptions": _codex_options(
                    model=self.state["model"],
                    fast_mode=self.state["fast-mode"],
                    include_effort=self.state["include_effort"],
                ),
            }
        if method == "session/set_config_option":
            cid, val = params["configId"], params["value"]
            if cid == "model":
                self.state["model"] = val
                if val == "gpt-6.3-astra" and self.state["fast-mode"] == "ultrafast":
                    self.state["fast-mode"] = "fast"
                self.state["include_effort"] = val != "gpt-6.2-sol"
            elif cid == "fast-mode":
                self.state["fast-mode"] = val
            elif cid == "reasoning_effort":
                self.state["reasoning_effort"] = val
            options = _codex_options(
                model=self.state["model"],
                fast_mode=self.state["fast-mode"],
                include_effort=self.state["include_effort"],
            )
            for item in options:
                if item["id"] == "reasoning_effort" and "reasoning_effort" in self.state:
                    item["currentValue"] = self.state["reasoning_effort"]
            return {"configOptions": options}
        raise AssertionError(f"Unexpected ACP method: {method}")

    def is_alive(self) -> bool:
        return True

    def close(self) -> None:
        pass


def _make_request(state_dir, cwd: str) -> SimpleNamespace:
    return SimpleNamespace(
        state_dir=state_dir,
        cwd=cwd,
        cancel_source=None,
        approval_mode="yolo",
        graph_id="default",
        node_instance_id="Codex",
        instruction="",
        connect_agentpark_mcp=False,
        access_role="developer",
    )


def test_updated_node_config_replaces_stale_legacy_session_meta_selections(tmp_path, monkeypatch):
    """Legacy session_meta.json carrying retired fast-mode/on must not override updated node config."""
    cwd = str(tmp_path)
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    (state_dir / "session.json").write_text(
        json.dumps({"session_id": "sid-codex-1", "cwd": cwd}),
        encoding="utf-8",
    )
    # Pre-fix session_meta.json without node_selections, carrying retired fast-mode/on.
    (state_dir / "session_meta.json").write_text(
        json.dumps({
            "target_id": "codex_acp",
            "session_id": "sid-codex-1",
            "selections": {"model": "gpt-6.3-astra", "fast-mode": "on", "reasoning_effort": "high"},
        }),
        encoding="utf-8",
    )

    state = {"model": "gpt-6.3-astra", "fast-mode": "fast", "include_effort": True}
    calls: list[tuple[str, dict]] = []
    monkeypatch.setattr(acp_agent, "AcpClient", lambda *a, **kw: _FakeCodexClient(state=state, calls=calls))
    monkeypatch.setattr(acp_agent, "build_acp_mcp_servers", lambda req, **kw: [])

    updated_node_selections = {"model": "gpt-6.3-astra", "fast-mode": "fast", "reasoning_effort": "low"}
    adapter = acp_agent.Adapter()
    adapter.open(_make_request(state_dir, cwd), [], {}, ("codex_acp", updated_node_selections), None)

    assert adapter.session_state.selections == updated_node_selections
    assert adapter.session_state.node_selections == updated_node_selections
    persisted = load_session_meta(state_dir)
    assert persisted["selections"] == updated_node_selections
    assert persisted["node_selections"] == updated_node_selections
    assert not any(
        m == "session/set_config_option" and p.get("value") == "on"
        for m, p in calls
    )


def test_external_acp_node_edit_overrides_session_while_unchanged_preserves_live_overrides(tmp_path, monkeypatch):
    """Unchanged node config preserves per-session set_control; editing node config replaces it."""
    cwd = str(tmp_path)
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    state = {"model": "gpt-6.3-astra", "fast-mode": "fast", "include_effort": True}
    calls: list[tuple[str, dict]] = []
    monkeypatch.setattr(acp_agent, "AcpClient", lambda *a, **kw: _FakeCodexClient(state=state, calls=calls))
    monkeypatch.setattr(acp_agent, "build_acp_mcp_servers", lambda req, **kw: [])

    initial_node = {"model": "gpt-6.3-astra", "fast-mode": "fast", "reasoning_effort": "low"}
    adapter1 = acp_agent.Adapter()
    adapter1.open(_make_request(state_dir, cwd), [], {}, ("codex_acp", initial_node), None)

    # Switch model to gpt-6.2-sol (drops reasoning_effort) and set fast-mode=ultrafast.
    adapter1.set_control("model", "gpt-6.2-sol")
    adapter1.set_control("fast-mode", "ultrafast")
    assert adapter1.session_state.selections == {"model": "gpt-6.2-sol", "fast-mode": "ultrafast"}

    # Switch back to gpt-6.3-astra -> runtime coerces fast-mode back to "fast" and restores reasoning_effort.
    # Reconciling selections prevents stale "ultrafast" from surviving into the next resume.
    adapter1.set_control("model", "gpt-6.3-astra")
    assert adapter1.session_state.selections == {"model": "gpt-6.3-astra", "fast-mode": "fast"}

    # Switch again to gpt-6.2-sol + ultrafast and verify resume with UNCHANGED node config keeps it.
    adapter1.set_control("model", "gpt-6.2-sol")
    adapter1.set_control("fast-mode", "ultrafast")
    adapter1.close()

    state.update({"model": "gpt-6.3-astra", "fast-mode": "fast", "include_effort": True})
    adapter2 = acp_agent.Adapter()
    adapter2.open(_make_request(state_dir, cwd), [], {}, ("codex_acp", initial_node), None)
    assert adapter2.session_state.selections == {"model": "gpt-6.2-sol", "fast-mode": "ultrafast"}
    adapter2.close()

    # Now edit node config (e.g. reset to {} or change fast-mode to "off"): must replace session override.
    edited_node = {"model": "gpt-6.3-astra", "fast-mode": "off"}
    state.update({"model": "gpt-6.3-astra", "fast-mode": "fast", "include_effort": True})
    adapter3 = acp_agent.Adapter()
    adapter3.open(_make_request(state_dir, cwd), [], {}, ("codex_acp", edited_node), None)
    assert adapter3.session_state.selections == edited_node
    assert adapter3.session_state.node_selections == edited_node
    adapter3.close()


def test_new_session_ignores_stale_session_meta_for_external_target(tmp_path, monkeypatch):
    """When session.json is missing/mismatched, stale session_meta.json must not leak into a new session."""
    cwd = str(tmp_path)
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    (state_dir / "session_meta.json").write_text(
        json.dumps({
            "target_id": "codex_acp",
            "session_id": "old-sid",
            "node_selections": {},
            "selections": {"fast-mode": "on"},
            "commands": [{"name": "stale", "description": "stale", "input_hint": ""}],
        }),
        encoding="utf-8",
    )
    state = {"model": "gpt-6.3-astra", "fast-mode": "fast", "include_effort": True}
    calls: list[tuple[str, dict]] = []
    monkeypatch.setattr(acp_agent, "AcpClient", lambda *a, **kw: _FakeCodexClient(state=state, calls=calls))
    monkeypatch.setattr(acp_agent, "build_acp_mcp_servers", lambda req, **kw: [])

    adapter = acp_agent.Adapter()
    adapter.open(_make_request(state_dir, cwd), [], {}, ("codex_acp", {}), None)
    assert adapter.session_state.selections == {}
    assert adapter.session_state.node_selections == {}
    assert adapter.session_state.commands == []


def test_acp_session_api_ignores_stale_meta_selections_after_node_config_change(tmp_path, monkeypatch):
    """GET acp-state with refresh must use updated node selections when session_meta is stale/legacy."""
    node_dir = tmp_path / "memories" / "default" / "Codex"
    node_dir.mkdir(parents=True)
    config_path = node_dir / "config.json"
    config = {
        "node_id": "Codex",
        "type_id": "acp_agent_node",
        "graph_id": "default",
        "working_path": str(tmp_path),
        "acp_config": {"target": "codex_acp", "selections": {"fast-mode": "fast"}},
    }
    config_path.write_text(json.dumps(config), encoding="utf-8")
    sess_dir = node_session_store.session_directory(str(config_path), node_session_store.DEFAULT_SESSION_ID)
    sess_dir.mkdir(parents=True, exist_ok=True)
    ctx = HarnessContext(str(config_path), str(sess_dir), {"graph_id": "default", "node_instance_id": "Codex", "access_role": "developer"})
    req = load_cli_request("acp_agent", ctx, config_override=config)
    req.state_dir.mkdir(parents=True, exist_ok=True)
    AcpSessionState(
        target_id="codex_acp",
        session_id="sid-1",
        controls=[{"id": "fast-mode", "type": "select", "label": "Fast mode", "current": "on", "options": [{"value": "on", "label": "On"}]}],
        selections={"fast-mode": "on"},
        node_selections={"fast-mode": "on"},
    ).save(req.state_dir)

    discovered = []

    def fake_discover(cfg):
        discovered.append(cfg)
        return {
            "target_id": "codex_acp",
            "capabilities": {"loadSession": True},
            "steering_supported": True,
            "controls": [{"id": "fast-mode", "type": "select", "label": "Speed", "current": "fast",
                          "options": [{"value": "off", "label": "Standard"}, {"value": "fast", "label": "Fast"}]}],
            "commands": [{"name": "compact", "description": "Compact context", "input_hint": ""}],
        }

    monkeypatch.setattr("src.web_backend.acp_session_api.discover_session_state", fake_discover)
    monkeypatch.setattr(HarnessProcesses, "_instance", HarnessProcesses())

    core = SimpleNamespace(
        access_api=SimpleNamespace(require_developer=lambda _req: None),
        graph_api=SimpleNamespace(require_graph_visible=lambda _g, _req: None),
        node_ops=SimpleNamespace(require_node_visible=lambda _n, _g, _req: None),
        graph_runtime=SimpleNamespace(
            _sanitize_graph_id=lambda g: g or "default",
            _resolve_existing_node_id=lambda _g, n: n,
            _node_config_path=lambda _n, _g: str(config_path),
        ),
    )
    domain = AcpSessionApiDomain(core)
    app = FastAPI()
    app.get("/acp-state")(domain.get_acp_session_state)

    with TestClient(app, client=("127.0.0.1", 8000)) as client:
        res = client.get("/acp-state", params={"node_id": "Codex", "session_id": node_session_store.DEFAULT_SESSION_ID, "refresh": "true"})
    assert res.status_code == 200, res.text
    body = res.json()
    assert discovered == [{"target": "codex_acp", "selections": {"fast-mode": "fast"}}]
    assert body["selections"] == {"fast-mode": "fast"}
    assert body["controls"][0]["current"] == "fast"
    assert body["commands"] == [{"name": "compact", "description": "Compact context", "input_hint": ""}]
    # Existing session_meta.json must remain untouched so Adapter.open still detects node config edits.
    saved_meta = json.loads((req.state_dir / "session_meta.json").read_text(encoding="utf-8"))
    assert saved_meta["node_selections"] == {"fast-mode": "on"}


def test_acp_session_api_discovers_and_caches_slash_commands_for_new_sessions(tmp_path, monkeypatch):
    """Opening a fresh ACP session probes slash commands once and caches them across reloads and sibling sessions."""
    node_dir = tmp_path / "memories" / "default" / "Codex"
    node_dir.mkdir(parents=True)
    config_path = node_dir / "config.json"
    config = {
        "node_id": "Codex",
        "type_id": "acp_agent_node",
        "graph_id": "default",
        "working_path": str(tmp_path),
        "acp_config": {"target": "codex_acp", "selections": {"fast-mode": "fast"}},
    }
    config_path.write_text(json.dumps(config), encoding="utf-8")
    sess_default = node_session_store.session_directory(str(config_path), node_session_store.DEFAULT_SESSION_ID)
    sess_default.mkdir(parents=True, exist_ok=True)
    second_session = node_session_store.create_session(str(config_path), title="Fresh tab")

    discovered = []

    def fake_discover(cfg):
        discovered.append(cfg)
        return {
            "target_id": "codex_acp",
            "capabilities": {"loadSession": True},
            "steering_supported": True,
            "controls": [{"id": "fast-mode", "type": "select", "label": "Speed", "current": cfg["selections"]["fast-mode"],
                          "options": [{"value": "off", "label": "Standard"}, {"value": "fast", "label": "Fast"}]}],
            "commands": [{"name": "review", "description": "Review changes", "input_hint": "<target>"}],
        }

    monkeypatch.setattr("src.web_backend.acp_session_api.discover_session_state", fake_discover)
    monkeypatch.setattr(HarnessProcesses, "_instance", HarnessProcesses())

    core = SimpleNamespace(
        access_api=SimpleNamespace(require_developer=lambda _req: None),
        graph_api=SimpleNamespace(require_graph_visible=lambda _g, _req: None),
        node_ops=SimpleNamespace(require_node_visible=lambda _n, _g, _req: None),
        graph_runtime=SimpleNamespace(
            _sanitize_graph_id=lambda g: g or "default",
            _resolve_existing_node_id=lambda _g, n: n,
            _node_config_path=lambda _n, _g: str(config_path),
        ),
    )
    domain = AcpSessionApiDomain(core)
    app = FastAPI()
    app.get("/acp-state")(domain.get_acp_session_state)

    with TestClient(app, client=("127.0.0.1", 8000)) as client:
        # 1. First open of a brand-new session triggers discovery and populates commands.
        first = client.get("/acp-state", params={"node_id": "Codex", "session_id": node_session_store.DEFAULT_SESSION_ID, "refresh": "true"})
        assert first.status_code == 200, first.text
        assert first.json()["commands"] == [{"name": "review", "description": "Review changes", "input_hint": "<target>"}]
        assert first.json()["steering_supported"] is True
        assert len(discovered) == 1

        # 2. Re-opening the same session hits discovery_cache.json without another probe.
        second = client.get("/acp-state", params={"node_id": "Codex", "session_id": node_session_store.DEFAULT_SESSION_ID, "refresh": "true"})
        assert second.status_code == 200, second.text
        assert second.json()["commands"] == [{"name": "review", "description": "Review changes", "input_hint": "<target>"}]
        assert len(discovered) == 1

        # 3. Opening a brand-new sibling session on the same node also hits the cache (even with refresh=false).
        sibling = client.get("/acp-state", params={"node_id": "Codex", "session_id": second_session["id"]})
        assert sibling.status_code == 200, sibling.text
        assert sibling.json()["commands"] == [{"name": "review", "description": "Review changes", "input_hint": "<target>"}]
        assert len(discovered) == 1

        # 4. Changing node selections invalidates the cache and probes once for the new selections.
        config["acp_config"]["selections"]["fast-mode"] = "off"
        config_path.write_text(json.dumps(config), encoding="utf-8")
        updated = client.get("/acp-state", params={"node_id": "Codex", "session_id": second_session["id"], "refresh": "true"})
        assert updated.status_code == 200, updated.text
        assert updated.json()["selections"] == {"fast-mode": "off"}
        assert updated.json()["controls"][0]["current"] == "off"
        assert len(discovered) == 2


def test_discover_session_state_collects_async_commands(tmp_path, monkeypatch):
    """discover_session_state captures available_commands_update emitted right after session/new."""
    import sys
    from contextlib import nullcontext
    from src.harness import acp_controls

    script = '''import sys, json, time
for line in sys.stdin:
    req = json.loads(line)
    m = req["method"]
    if m == "initialize":
        print(json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": {
            "protocolVersion": 1,
            "agentCapabilities": {"loadSession": True},
            "_meta": {"steering": {"supported": True}},
        }}))
    elif m == "session/new":
        print(json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": {
            "sessionId": "disc-1",
            "configOptions": [{
                "id": "model", "type": "select", "name": "Model", "currentValue": "m1",
                "options": [{"value": "m1", "name": "M1"}],
            }],
        }}))
        time.sleep(0.05)
        print(json.dumps({"jsonrpc": "2.0", "method": "session/update", "params": {
            "sessionId": "disc-1",
            "update": {
                "sessionUpdate": "available_commands_update",
                "availableCommands": [{"name": "/status", "description": "Show status", "input": {"hint": "[detail]"}}],
            },
        }}))
'''
    monkeypatch.setattr(acp_controls, "get_workspace_root", lambda: str(tmp_path))
    monkeypatch.setattr(acp_controls, "runtime_lease", lambda _id: nullcontext())
    monkeypatch.setattr(acp_controls, "command_argv", lambda _id: [sys.executable, "-u", "-c", script])
    monkeypatch.setitem(acp_controls.TARGETS, "codex_acp", SimpleNamespace(
        installation="codex_acp",
        label="Codex ACP",
        configure_env=lambda _env: None,
        launch_args=lambda _mode, discovery=False: (),
    ))

    state = acp_controls.discover_session_state({"target": "codex_acp", "selections": {}}, command_settle_seconds=2.0)
    assert state["controls"][0]["id"] == "model"
    assert state["commands"] == [{"name": "status", "description": "Show status", "input_hint": "[detail]"}]
    assert state["steering_supported"] is True
    assert state["capabilities"] == {"loadSession": True}
