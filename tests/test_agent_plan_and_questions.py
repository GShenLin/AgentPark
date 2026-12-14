"""Tests for ask_user lightweight questions + chat interruption and update_plan live checklist."""
from __future__ import annotations

import json
import threading
import time
from types import SimpleNamespace

from functions.user_interaction_tools import ask_user
from nodes.agent_stream_runtime import AgentStreamRuntime
from src import user_interaction_store as store
from src.runtime_context.agent_runtime_context import AgentRuntimeContext, bind_agent_runtime_context
from src.tool.plan_tools import update_plan
from src.user_interaction_questions import OTHER_OPTION_VALUE
from src.web_backend.node_live_output import NodeLiveOutputStore
from src.web_backend.node_runtime_events.sink import NodeRuntimeEventSink


def _make_agent(callback, *, consume_mid_turn=None):
    agent = SimpleNamespace(
        provider_name="GPT_Example",
        config={"graph_id": "default", "node_instance_id": "Agent1", "DisplayName": "Agent1"},
        tool_event_callback=callback,
    )
    bind_agent_runtime_context(
        agent,
        AgentRuntimeContext(
            graph_id="default",
            node_id="Agent1",
            consume_mid_turn_user_inputs=consume_mid_turn,
        ),
    )
    return agent


def test_ask_user_questions_shorthand_roundtrip(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "get_memories_root", lambda: tmp_path)
    seen_schemas = []

    def on_event(event):
        if event.get("stage") == "user_interaction_created":
            notice = json.loads(event["message"])
            item = store.read_interaction_request(notice["request_id"])
            seen_schemas.append(item["schema"])
            store.submit_interaction_response(
                item["id"],
                {"values": {"q_1": "1", "q_2": ["2"], "custom_note": "优先兼容现有接口"}, "files": {}},
                "submitted",
            )

    agent = _make_agent(on_event)
    raw = ask_user(
        title="确认实现方案",
        questions=[
            {"question": "是否复用现有配置字段？", "options": ["(Recommended) 复用现有字段", "新建独立字段"]},
            {"question": "覆盖哪些平台？", "options": ["Windows", "Linux", "macOS"], "is_multi_select": True},
        ],
        agent=agent,
    )
    payload = json.loads(raw)
    assert payload["status"] == "completed"
    assert seen_schemas[0]["kind"] == "ask_user_questions"
    assert seen_schemas[0]["fields"][0]["default"] == "1"
    assert seen_schemas[0]["fields"][0]["options"][-1]["value"] == OTHER_OPTION_VALUE
    assert payload["answers"][0]["selected"] == ["(Recommended) 复用现有字段"]
    assert payload["answers"][1]["selected"] == ["Linux"]
    assert "优先兼容现有接口" in payload["answer_summary"]


def test_ask_user_rejects_both_fields_and_questions(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "get_memories_root", lambda: tmp_path)
    agent = _make_agent(lambda _ev: None)
    raw = ask_user(
        title="冲突参数",
        fields=[{"id": "a", "type": "text", "label": "A"}],
        questions=[{"question": "Q1", "options": ["A", "B"]}],
        agent=agent,
    )
    payload = json.loads(raw)
    assert payload["status"] == "error"
    assert "either fields or questions" in payload["error"]


def test_ask_user_auto_closes_when_user_replies_directly_in_chat(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "get_memories_root", lambda: tmp_path)
    created_ids: list[str] = []
    chat_queue: list[dict] = []

    def on_event(event):
        if event.get("stage") == "user_interaction_created":
            notice = json.loads(event["message"])
            created_ids.append(notice["request_id"])
            # Simulate user typing directly in chat box instead of using popup
            def push_chat():
                time.sleep(0.05)
                chat_queue.append({"role": "user", "content": "直接选方案 1，不用弹窗了"})
            threading.Thread(target=push_chat, daemon=True).start()

    def consume_chat():
        items = list(chat_queue)
        chat_queue.clear()
        return items

    agent = _make_agent(on_event, consume_mid_turn=consume_chat)
    raw = ask_user(
        title="选择方案",
        questions=[{"question": "用哪个方案？", "options": ["方案 1", "方案 2"]}],
        timeout_sec=30,
        agent=agent,
    )
    payload = json.loads(raw)
    assert payload["status"] == "replied_in_chat"
    assert payload["chat_messages"] == [{"role": "user", "content": "直接选方案 1，不用弹窗了"}]
    assert len(created_ids) == 1
    assert store.read_interaction_request(created_ids[0])["status"] == "cancelled"


def test_ask_user_cancel_returns_chat_fallback_hint(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "get_memories_root", lambda: tmp_path)

    def on_event(event):
        if event.get("stage") == "user_interaction_created":
            notice = json.loads(event["message"])
            store.submit_interaction_response(notice["request_id"], {"error": "稍后回复"}, "cancelled")

    agent = _make_agent(on_event)
    raw = ask_user(
        title="选择方案",
        questions=[{"question": "确认吗？", "options": ["是", "否"]}],
        agent=agent,
    )
    payload = json.loads(raw)
    assert payload["status"] == "cancelled"
    assert "hint" in payload


def test_update_plan_emits_live_activity_and_attaches_metadata(tmp_path):
    live_store = NodeLiveOutputStore()
    config_path = tmp_path / "config.json"
    config_path.write_text("{}", encoding="utf-8")
    sink = NodeRuntimeEventSink(
        graph_id="default",
        node_id="Agent1",
        node_type_id="agent_node",
        config_path=str(config_path),
        trace_id="trace-plan-1",
        depth=0,
        stream_last_text="",
        log_graph_event=lambda *a, **kw: None,
        append_tool_call_entry=lambda *a, **kw: None,
        update_live_activity=live_store.update_activity,
        conversation_directory=str(tmp_path),
    )
    stream_runtime = AgentStreamRuntime(sink.handle)
    agent = _make_agent(stream_runtime.on_tool_event)

    raw = update_plan(
        entries=[
            {"content": "Inspect codebase", "status": "completed", "priority": "high"},
            {"content": "Implement feature", "status": "in_progress"},
            {"content": "Run unit tests", "status": "pending", "priority": "low"},
        ],
        agent=agent,
    )
    receipt = json.loads(raw)
    assert receipt == {"status": "ok", "tool": "update_plan", "total": 3, "completed": 1, "in_progress": 1, "pending": 1}
    live_blocks = live_store.get("default", "Agent1")["activity_blocks"]
    assert live_blocks[-1]["type"] == "plan"
    assert live_blocks[-1]["status"] == "in_progress"
    assert live_blocks[-1]["details"]["entries"] == [
        {"content": "Inspect codebase", "status": "completed", "priority": "high"},
        {"content": "Implement feature", "status": "in_progress", "priority": "medium"},
        {"content": "Run unit tests", "status": "pending", "priority": "low"},
    ]

    attached = stream_runtime.attach_runtime_tool_calls({"response": "done"})
    assert len(attached["response_metadata"]["plan_entries"]) == 3

    # Validation failures return structured errors
    bad = json.loads(update_plan(entries=[{"content": "x", "status": "bogus"}], agent=agent))
    assert bad["status"] == "error"
    empty = json.loads(update_plan(entries=[], agent=agent))
    assert empty["status"] == "error"
