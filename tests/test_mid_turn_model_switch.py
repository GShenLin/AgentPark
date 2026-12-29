"""Tests for mid-turn model switching, ModelPreferenceGuard preserve/resume, and ACP pending control queueing."""
from __future__ import annotations

from contextlib import nullcontext
from dataclasses import replace
import json
import threading
import time
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from nodes.codex_node.runtime.model_catalog import CodexModelDescriptor
from nodes.codex_node.runtime.session_manager import CodexSessionManager, CodexSessionSpec
from nodes.codex_node.runtime.turn_controls import ModelPreferenceGuard
from src.harness.acp_session_state import AcpSessionState
from src.harness.process_manager import HarnessProcesses
from src.node_storage import node_session_store
from src.node_storage.node_session_turns import set_inflight_sessions
from src.node_storage.runtime_state_memory_store import runtime_state_memory_store
from src.web_backend.acp_session_api import (
    AcpControlChange,
    AcpSessionApiDomain,
    drain_pending_acp_controls,
)


def _astra_descriptor() -> CodexModelDescriptor:
    return CodexModelDescriptor(
        model_id="gpt-6.3-astra",
        display_name="GPT-6.3-Astra",
        is_default=True,
        default_reasoning_effort="medium",
        supported_reasoning_efforts=("low", "medium", "high", "xhigh", "persistent"),
        service_tiers=("fast", "priority"),
    )


def _mini_descriptor() -> CodexModelDescriptor:
    return CodexModelDescriptor(
        model_id="gpt-5-mini",
        display_name="GPT-5-Mini",
        is_default=False,
        default_reasoning_effort="medium",
        supported_reasoning_efforts=("low", "medium", "high"),
        service_tiers=(),
    )


def test_model_preference_guard_pauses_and_auto_resumes_preferences():
    astra = _astra_descriptor()
    mini = _mini_descriptor()
    guard = ModelPreferenceGuard(preferred_service_tier="fast", preferred_reasoning_effort="persistent")

    # 1. Compatible model keeps both preferences with no pause notice.
    r1 = guard.resolve_for_model(astra)
    assert r1.effective_service_tier == "fast"
    assert r1.effective_reasoning_effort == "persistent"
    assert r1.paused_preferences == {}
    assert r1.notices == ()

    # 2. Switch to incompatible model -> pauses both preferences instead of clearing them, emits notices.
    r2 = guard.resolve_for_model(mini)
    assert r2.effective_service_tier == ""
    assert r2.effective_reasoning_effort == "medium"
    assert r2.paused_preferences == {"service_tier": "fast", "reasoning_effort": "persistent"}
    assert [n["stage"] for n in r2.notices] == ["preference_paused", "preference_paused"]

    # 3. Switch back to compatible model -> automatically resumes both saved preferences!
    r3 = guard.resolve_for_model(astra)
    assert r3.effective_service_tier == "fast"
    assert r3.effective_reasoning_effort == "persistent"
    assert r3.paused_preferences == {}
    assert r3.resumed_preferences == {"service_tier": "fast", "reasoning_effort": "persistent"}
    assert [n["stage"] for n in r3.notices] == ["preference_resumed", "preference_resumed"]

    # 4. Explicit user clear removes paused preference permanently.
    guard.resolve_for_model(mini)
    r4 = guard.resolve_for_model(mini, requested_service_tier="")
    assert "service_tier" not in r4.paused_preferences
    r5 = guard.resolve_for_model(astra)
    assert r5.effective_service_tier == ""
    assert r5.effective_reasoning_effort == "persistent"


def test_codex_session_manager_hot_switches_and_queues_mid_turn_without_restarting_process(tmp_path):
    created_clients: list = []
    turn_calls: list[dict] = []
    turn1_entered = threading.Event()
    release_turn1 = threading.Event()

    class _FakeGateway:
        def register(self, _pid, *, model=""): return SimpleNamespace(base_url="http://127.0.0.1:9999", token="tok")
        def release(self, _tok): pass
        def observe_requests(self, _tok, _cb): return nullcontext()

    catalog_data = [
        {
            "id": "gpt-6.3-astra",
            "model": "gpt-6.3-astra",
            "isDefault": True,
            "defaultReasoningEffort": "medium",
            "supportedReasoningEfforts": [
                {"reasoningEffort": e} for e in ("low", "medium", "high", "persistent")
            ],
            "serviceTiers": [{"id": "fast"}, {"id": "priority"}],
        },
        {
            "id": "gpt-5-mini",
            "model": "gpt-5-mini",
            "isDefault": False,
            "defaultReasoningEffort": "medium",
            "supportedReasoningEfforts": [{"reasoningEffort": e} for e in ("low", "medium", "high")],
            "serviceTiers": [],
        },
    ]

    class _FakeClient:
        def __init__(self, _cmd: str) -> None:
            self.alive = True
            self.closed_count = 0
            created_clients.append(self)

        def is_alive(self) -> bool: return self.alive
        def close(self) -> None:
            self.alive = False
            self.closed_count += 1

        def request(self, method: str, _params: dict, **_kw):
            if method == "model/list":
                return {"data": catalog_data, "nextCursor": None}
            raise AssertionError(method)

        def start_thread_with_result(self, **kwargs):
            return SimpleNamespace(thread_id="thr-hot-1", thread={"id": "thr-hot-1", "turns": []})

        def run_turn(self, thread_id, text, *, turn_overrides=None, **_kw):
            turn_calls.append({"thread_id": thread_id, "text": text, "overrides": turn_overrides})
            if text == "turn-1":
                turn1_entered.set()
                release_turn1.wait(5)
            return f"ok:{text}"

    mgr = CodexSessionManager(gateway=_FakeGateway(), client_factory=_FakeClient)
    spec_astra = CodexSessionSpec(
        session_key="hot-sess",
        provider_id="openai",
        model="gpt-6.3-astra",
        command="codex",
        cwd=str(tmp_path),
        sandbox="workspace-write",
        state_path=str(tmp_path / "state.json"),
        reasoning_effort="persistent",
        service_tier="fast",
    )

    # 1. Start turn-1 in background; queue a mid-turn model switch to gpt-5-mini while turn-1 is inflight.
    result_box: list[str] = []
    t1 = threading.Thread(target=lambda: result_box.append(mgr.run_turn(spec_astra, "turn-1")), daemon=True)
    t1.start()
    assert turn1_entered.wait(2.0)

    queued = mgr.queue_model_switch("hot-sess", model="gpt-5-mini")
    assert queued["status"] == "queued_for_next_turn"
    assert queued["model"] == "gpt-5-mini"

    release_turn1.set()
    t1.join(3)
    assert result_box == ["ok:turn-1"]
    assert len(created_clients) == 1 and created_clients[0].closed_count == 0

    # 2. Next turn applies the queued model switch to gpt-5-mini without recreating the process, pausing fast + persistent!
    events_t2: list[dict] = []
    assert mgr.run_turn(spec_astra, "turn-2", event_handler=events_t2.append) == "ok:turn-2"
    assert len(created_clients) == 1
    assert turn_calls[1]["overrides"] == {"model": "gpt-5-mini", "effort": "medium"}
    assert any(e.get("params", {}).get("stage") == "preference_paused" for e in events_t2)
    pref_state = mgr.get_preference_state("hot-sess")
    assert pref_state["preference_guard"]["paused_preferences"] == {
        "service_tier": "fast",
        "reasoning_effort": "persistent",
    }

    # 3. Switch back to gpt-6.3-astra via spec change -> STILL reuses same process & auto-resumes fast + persistent!
    events_t3: list[dict] = []
    spec_back = replace(spec_astra, model="gpt-6.3-astra", service_tier="fast", reasoning_effort="persistent")
    assert mgr.run_turn(spec_back, "turn-3", event_handler=events_t3.append) == "ok:turn-3"
    assert len(created_clients) == 1
    assert turn_calls[2]["overrides"] == {"model": "gpt-6.3-astra", "effort": "persistent", "serviceTier": "fast"}
    assert any(e.get("params", {}).get("stage") == "preference_resumed" for e in events_t3)

    # 4. Structural change (sandbox) MUST still close and recreate the session.
    spec_structural = replace(spec_back, sandbox="read-only")
    assert mgr.run_turn(spec_structural, "turn-4") == "ok:turn-4"
    assert len(created_clients) == 2
    assert created_clients[0].closed_count == 1
    mgr.close_all()


def test_acp_session_api_queues_mid_turn_model_mode_controls_and_flushes_when_idle(tmp_path, monkeypatch):
    node_dir = tmp_path / "memories" / "default" / "AcpNode"
    node_dir.mkdir(parents=True)
    config_path = node_dir / "config.json"
    config = {
        "node_id": "AcpNode",
        "type_id": "acp_agent_node",
        "graph_id": "default",
        "working_path": str(tmp_path),
        "acp_config": {"target": "codex_acp", "selections": {}},
    }
    config_path.write_text(json.dumps(config), encoding="utf-8")
    sess_id = node_session_store.DEFAULT_SESSION_ID
    sess_dir = node_session_store.session_directory(str(config_path), sess_id)
    sess_dir.mkdir(parents=True, exist_ok=True)
    drain_pending_acp_controls(str(sess_dir))

    applied_controls: list[tuple[str, object]] = []
    queued_on_adapter: list[tuple[str, object]] = []

    class _FakeAdapter:
        def __init__(self) -> None:
            self.session_state = AcpSessionState(
                target_id="codex_acp",
                session_id="sid-1",
                controls=[
                    {"id": "model", "type": "select", "label": "Model", "current": "gpt-6.3-astra", "options": []},
                    {"id": "fast-mode", "type": "select", "label": "Speed", "current": "fast", "options": []},
                ],
                selections={"model": "gpt-6.3-astra", "fast-mode": "fast"},
                node_selections={},
            )

        def is_alive(self) -> bool: return True
        def prepare(self, _ctx): pass
        def close(self): pass

        def queue_control(self, cid, val):
            queued_on_adapter.append((cid, val))

        def set_control(self, cid, val):
            applied_controls.append((cid, val))
            self.session_state.selections[cid] = val
            return self.session_state.to_dict()

    processes = HarnessProcesses()
    with processes.lock:
        entry = processes._entry("acp_agent", str(sess_dir))
        entry.adapter = _FakeAdapter()
        entry.state = "running"
    monkeypatch.setattr(HarnessProcesses, "_instance", processes)
    monkeypatch.setattr("src.harness.install_manager.install_root", lambda hid: tmp_path / "inst" / hid)
    monkeypatch.setattr("src.web_backend.acp_session_api.has_owner_access", lambda _req: True)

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
    app.post("/acp-controls")(domain.set_acp_session_control)

    # Mark session as inflight in runtime_state_memory_store.
    runtime_state_memory_store.update(
        str(config_path),
        lambda state: set_inflight_sessions(state, {sess_id: {"session_id": sess_id, "task_id": "t-1"}}),
    )

    try:
        with TestClient(app, client=("127.0.0.1", 8000)) as client:
            # 1. Model control during inflight turn queues cleanly instead of 409!
            res_model = client.post(
                "/acp-controls",
                params={"node_id": "AcpNode", "session_id": sess_id},
                json={"config_id": "model", "value": "gpt-6.2-sol"},
            )
            assert res_model.status_code == 200, res_model.text
            body = res_model.json()
            assert body["status"] == "queued_for_next_turn"
            assert body["queued"] is True
            assert body["pending_controls"] == {"model": "gpt-6.2-sol"}
            assert queued_on_adapter == [("model", "gpt-6.2-sol")]

            # 2. Structural/unknown control without apply_when_idle still returns HTTP 409.
            res_conflict = client.post(
                "/acp-controls",
                params={"node_id": "AcpNode", "session_id": sess_id},
                json={"config_id": "sandbox_root", "value": "/other"},
            )
            assert res_conflict.status_code == 409

            # 3. Explicit apply_when_idle=True queues even non-default controls.
            res_idle_flag = client.post(
                "/acp-controls",
                params={"node_id": "AcpNode", "session_id": sess_id},
                json={"config_id": "fast-mode", "value": "off", "apply_when_idle": True},
            )
            assert res_idle_flag.status_code == 200
            assert res_idle_flag.json()["pending_controls"] == {"model": "gpt-6.2-sol", "fast-mode": "off"}

            # 4. GET acp-state exposes pending_controls.
            state_res = client.get("/acp-state", params={"node_id": "AcpNode", "session_id": sess_id})
            assert state_res.status_code == 200
            assert state_res.json()["pending_controls"] == {"model": "gpt-6.2-sol", "fast-mode": "off"}

        # 5. Once idle, flush_pending_acp_controls applies all queued controls and clears pending queue.
        runtime_state_memory_store.update(str(config_path), lambda state: set_inflight_sessions(state, {}))
        flushed = domain.flush_pending_acp_controls("AcpNode", sess_id, request=None)
        assert flushed is not None
        assert flushed["pending_controls"] == {}
        assert applied_controls == [("model", "gpt-6.2-sol"), ("fast-mode", "off")]
    finally:
        runtime_state_memory_store.update(str(config_path), lambda state: set_inflight_sessions(state, {}))
        drain_pending_acp_controls(str(sess_dir))
        processes.close_all()


def test_apply_pending_responses_round_switch_syncs_provider_options_and_notices():
    from types import MappingProxyType
    from src.providers.agent_invocation import AgentInvocation
    from src.providers.mid_turn_model_switch import (
        MidTurnModelSwitch,
        apply_pending_responses_round_switch,
        queue_agent_model_switch,
    )
    from src.providers.parameter_mapping import PROVIDER_PARAMETER_MAPPINGS

    notices: list[dict] = []
    fake_runtime = SimpleNamespace(
        provider_name="openai",
        selected_model_id="gpt-5.4",
        config={"type": "openai", "model": "gpt-5.4", "responsesApi": True},
        tool_event_callback=notices.append,
        _agent_invocation=AgentInvocation(
            provider_id="openai",
            provider_type="openai",
            mapping=PROVIDER_PARAMETER_MAPPINGS["openai"],
            send_kwargs=MappingProxyType({"reasoning_effort": "high", "web_search": "enabled"}),
            excluded_fields=MappingProxyType({}),
        ),
    )
    queue_agent_model_switch(
        fake_runtime,
        MidTurnModelSwitch(
            model_id="gpt-4o-mini",
            provider_config={"type": "openai", "model": "gpt-4o-mini", "responsesApi": False},
        ),
    )
    provider_options = {"reasoning_effort": "high"}
    switched, web_mode = apply_pending_responses_round_switch(
        fake_runtime, provider_options, web_search_mode="enabled",
    )
    assert switched is True
    assert fake_runtime.selected_model_id == "gpt-4o-mini"
    assert fake_runtime.config["model"] == "gpt-4o-mini"
    assert web_mode == "disabled"
    assert provider_options["reasoning_effort"] == "high"
    assert any(n["event"] == "preference_paused" and n["field"] == "web_search" for n in notices)


def test_apply_pending_acp_controls_to_adapter_requeues_only_unapplied_on_partial_failure(tmp_path):
    import pytest
    from src.web_backend.acp_session_api import (
        apply_pending_acp_controls_to_adapter,
        peek_pending_acp_controls,
        queue_pending_acp_control,
    )

    sess_dir = str(tmp_path / "sess")
    drain_pending_acp_controls(sess_dir)
    queue_pending_acp_control(sess_dir, "model", "gpt-5.4")
    queue_pending_acp_control(sess_dir, "mode", "plan")

    applied: list[tuple[str, object]] = []

    class _PartialAdapter:
        def set_control(self, cid, val):
            if cid == "mode":
                raise RuntimeError("transient error")
            applied.append((cid, val))

    with pytest.raises(RuntimeError, match="transient error"):
        apply_pending_acp_controls_to_adapter(sess_dir, _PartialAdapter())
    assert applied == [("model", "gpt-5.4")]
    assert peek_pending_acp_controls(sess_dir) == {"mode": "plan"}
    drain_pending_acp_controls(sess_dir)
