"""Tests for ACP user-question popup integration and session persistence."""
from __future__ import annotations

import json
from types import SimpleNamespace

from src import user_interaction_store as store
from src.harness.acp_question import (
    OTHER_OPTION_VALUE,
    NodeQuestion,
    build_acp_question_schema,
    extract_acp_questions,
    format_acp_question_answer,
)
from src.harness.acp_turn import run_acp_turn
from src.harness.adapters import acp_agent
from src.harness.events import HarnessEvents


QUESTIONS_PAYLOAD = {
    "questions": [
        {
            "is_multi_select": False,
            "options": ["(Recommended) 方案 A", "方案 B"],
            "question": "职业卡级时如何处理经验广播？",
        },
        {
            "is_multi_select": True,
            "options": ["出战宠", "携带栏全部宠物", "仓库宠物"],
            "question": "随行历练给哪些宠物加经验？",
        },
    ]
}


def test_build_and_format_acp_question_schema_and_answers():
    questions = extract_acp_questions({
        "c1": {"name": "ask_question", "arguments": QUESTIONS_PAYLOAD},
        "c2": {"name": "build", "arguments": QUESTIONS_PAYLOAD, "background": True},
    })
    assert len(questions) == 2
    schema = build_acp_question_schema(questions, target_label="antigravity", cwd=r"E:\Project\MF_5.6")
    assert schema["kind"] == "acp_question"
    assert schema["confirm_label"] == "提交回答"
    assert schema["cancel_label"] == "稍后在对话中回复"
    q1_field, q2_field, note_field = schema["fields"]
    assert q1_field["type"] == "select"
    assert q1_field["default"] == "1"
    assert q1_field["options"][-1]["value"] == OTHER_OPTION_VALUE
    assert q2_field["type"] == "multiselect"
    assert note_field["id"] == "custom_note"

    formatted = format_acp_question_answer(
        questions,
        {"values": {"q_1": "1", "q_2": ["1", "2"], "custom_note": "先只改 C++"}, "files": {}},
    )
    assert "[1] (Recommended) 方案 A" in formatted
    assert "[1] 出战宠, [2] 携带栏全部宠物" in formatted
    assert "补充说明: 先只改 C++" in formatted

    other_formatted = format_acp_question_answer(
        questions,
        {"values": {"q_1": OTHER_OPTION_VALUE, "q_2": [], "custom_note": "自定义规则"}, "files": {}},
    )
    assert "其他（见下方补充说明）" in other_formatted
    assert "补充说明: 自定义规则" in other_formatted

    single_multi = [{"question": "Choose colors", "options": ["Red", "Blue"], "is_multi_select": True}]
    assert format_acp_question_answer(single_multi, {"values": {"q_1": [], "custom_note": ""}}) == ""


def test_node_question_dialog_roundtrip_submits_answer_in_same_turn(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "get_memories_root", lambda: tmp_path)
    sent_prompts: list[str] = []
    pending_snapshots: list[dict] = []
    emitted: list[dict] = []

    class FakeClient:
        def __init__(self):
            self.on_update = None

        def is_alive(self):
            return True

        def request(self, method, params, **kwargs):
            assert method == "session/prompt"
            sent_prompts.append(params["prompt"][0]["text"])
            if len(sent_prompts) == 1:
                self.on_update({
                    "sessionId": "s1",
                    "update": {
                        "sessionUpdate": "tool_call",
                        "toolCallId": "call_q1",
                        "name": "ask_question",
                        "status": "in_progress",
                        "title": "Run ask_question",
                        "rawInput": QUESTIONS_PAYLOAD,
                    },
                })
                self.on_update({
                    "sessionId": "s1",
                    "update": {
                        "sessionUpdate": "tool_call_update",
                        "toolCallId": "call_q1",
                        "name": "ask_question",
                        "status": "pending",
                        "rawInput": QUESTIONS_PAYLOAD,
                    },
                })
                self.on_update({
                    "sessionId": "s1",
                    "update": {
                        "sessionUpdate": "agent_message_chunk",
                        "content": {"type": "text", "text": "\n请确认以下两个问题\n"},
                    },
                })
                return {"stopReason": "end_turn", "usage": {"inputTokens": 100, "outputTokens": 20}}
            self.on_update({
                "sessionId": "s1",
                "update": {
                    "sessionUpdate": "tool_call_update",
                    "toolCallId": "call_q1",
                    "name": "ask_question",
                    "status": "completed",
                    "rawInput": QUESTIONS_PAYLOAD,
                },
            })
            self.on_update({
                "sessionId": "s1",
                "update": {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": "收到，开始按你的选择实现！"},
                },
            })
            return {"stopReason": "end_turn", "usage": {"inputTokens": 50, "outputTokens": 15}}

    def on_event(event):
        emitted.append(event)
        if event.get("type") == "runtime_notice" and event.get("stage") == "user_interaction_created":
            notice = json.loads(event["message"])
            item = store.read_interaction_request(notice["request_id"])
            assert item["schema"]["kind"] == "acp_question"
            store.submit_interaction_response(
                item["id"],
                {"values": {"q_1": "2", "q_2": ["1"], "custom_note": ""}, "files": {}},
                "submitted",
            )

    req = SimpleNamespace(
        instruction="",
        consume_user_inputs=None,
        input_envelope=None,
        acp_config=("antigravity", {}),
        cwd=str(tmp_path),
        graph_id="default",
        node_instance_id="ACP Agent",
        cancel_source=None,
    )
    client = FakeClient()
    events = HarnessEvents("acp_agent", "acp:native", on_event)
    result = run_acp_turn(
        client,
        "s1",
        "实现经验值公式",
        req,
        events,
        on_question=NodeQuestion(req, events, client.is_alive),
        on_pending_tools_update=lambda tools: pending_snapshots.append(dict(tools)),
    )
    assert result.text == "收到，开始按你的选择实现！"
    assert len(sent_prompts) == 2
    assert "[2] 方案 B" in sent_prompts[1]
    assert "[1] 出战宠" in sent_prompts[1]
    assert "call_q1" in pending_snapshots[0]
    assert pending_snapshots[-1] == {}
    committed_texts = [e["text"] for e in emitted if e.get("type") == "node_assistant_message_committed"]
    assert committed_texts == ["\n请确认以下两个问题\n", "收到，开始按你的选择实现！"]


def test_node_question_cancel_persists_pending_and_resumes_after_restart(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "get_memories_root", lambda: tmp_path)
    state_dir = tmp_path / "state"
    turn_number = {"n": 0}

    class FakeAdapterClient:
        def __init__(self, argv, *, on_update, on_client_request=None, on_close=None, **kwargs):
            self.on_update = on_update
            self.on_close = on_close

        def is_alive(self):
            return True

        def request(self, method, params, **kwargs):
            if method == "initialize":
                return {
                    "protocolVersion": 1,
                    "agentCapabilities": {"loadSession": True, "sessionCapabilities": {"resume": {}}},
                }
            if method in {"session/new", "session/resume"}:
                return {"sessionId": "sid-persist", "configOptions": []}
            if method == "session/prompt":
                turn_number["n"] += 1
                if turn_number["n"] == 1:
                    self.on_update({
                        "sessionId": "sid-persist",
                        "update": {
                            "sessionUpdate": "tool_call",
                            "toolCallId": "call_persist_1",
                            "name": "ask_question",
                            "status": "in_progress",
                            "title": "Run ask_question",
                            "rawInput": QUESTIONS_PAYLOAD,
                        },
                    })
                    self.on_update({
                        "sessionId": "sid-persist",
                        "update": {
                            "sessionUpdate": "tool_call_update",
                            "toolCallId": "call_persist_1",
                            "name": "ask_question",
                            "status": "pending",
                            "rawInput": QUESTIONS_PAYLOAD,
                        },
                    })
                    self.on_update({
                        "sessionId": "sid-persist",
                        "update": {
                            "sessionUpdate": "agent_message_chunk",
                            "content": {"type": "text", "text": "请在对话中回复选项"},
                        },
                    })
                    return {"stopReason": "end_turn"}
                self.on_update({
                    "sessionId": "sid-persist",
                    "update": {
                        "sessionUpdate": "tool_call_update",
                        "toolCallId": "call_persist_1",
                        "name": "ask_question",
                        "status": "completed",
                    },
                })
                self.on_update({
                    "sessionId": "sid-persist",
                    "update": {
                        "sessionUpdate": "agent_message_chunk",
                        "content": {"type": "text", "text": "重启后继续完成！"},
                    },
                })
                return {"stopReason": "end_turn"}
            raise AssertionError(method)

        def close(self):
            if self.on_close:
                self.on_close()

    monkeypatch.setattr(acp_agent, "AcpClient", FakeAdapterClient)

    def cancel_dialog(event):
        if event.get("type") == "runtime_notice" and event.get("stage") == "user_interaction_created":
            notice = json.loads(event["message"])
            store.submit_interaction_response(notice["request_id"], {"error": "稍后回复"}, "cancelled")

    req = SimpleNamespace(
        state_dir=state_dir,
        cwd=str(tmp_path),
        cancel_source=None,
        connect_agentpark_mcp=False,
        graph_id="default",
        node_instance_id="ACP Agent",
        approval_mode="yolo",
        instruction="",
        consume_user_inputs=None,
        input_envelope=None,
        acp_config=("antigravity", {}),
    )

    adapter1 = acp_agent.Adapter()
    adapter1.open(req, [], {}, ("antigravity", {}), HarnessEvents("acp_agent", "acp:native", None))
    turn1_events: list[dict] = []
    res1 = adapter1.turn(
        "问我问题",
        req,
        HarnessEvents("acp_agent", "acp:native", lambda e: (turn1_events.append(e), cancel_dialog(e))),
    )
    assert res1.text == "请在对话中回复选项"
    saved_meta = json.loads((state_dir / "session_meta.json").read_text(encoding="utf-8"))
    assert "call_persist_1" in saved_meta["pending_tools"]
    assert len([e for e in turn1_events if e.get("type") == "node_assistant_message_committed"]) == 1
    adapter1.close()

    adapter2 = acp_agent.Adapter()
    adapter2.open(req, [], {}, ("antigravity", {}), HarnessEvents("acp_agent", "acp:native", None))
    assert "call_persist_1" in adapter2.session_state.pending_tools
    res2 = adapter2.turn("1", req, HarnessEvents("acp_agent", "acp:native", None))
    assert res2.text == "重启后继续完成！"
    saved_meta_after = json.loads((state_dir / "session_meta.json").read_text(encoding="utf-8"))
    assert saved_meta_after["pending_tools"] == {}
    adapter2.close()


def test_node_question_dialog_interrupted_by_direct_chat_input(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "get_memories_root", lambda: tmp_path)
    sent_prompts: list[str] = []
    queued_inputs: list[str] = []
    created_ids: list[str] = []

    class FakeClient:
        def __init__(self):
            self.on_update = None

        def is_alive(self):
            return True

        def request(self, method, params, **kwargs):
            sent_prompts.append(params["prompt"][0]["text"])
            if len(sent_prompts) == 1:
                self.on_update({
                    "sessionId": "s1",
                    "update": {
                        "sessionUpdate": "tool_call",
                        "toolCallId": "call_chat_1",
                        "name": "ask_question",
                        "status": "pending",
                        "title": "Run ask_question",
                        "rawInput": QUESTIONS_PAYLOAD,
                    },
                })
                self.on_update({
                    "sessionId": "s1",
                    "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "问题正文"}},
                })
                return {"stopReason": "end_turn"}
            self.on_update({
                "sessionId": "s1",
                "update": {"sessionUpdate": "tool_call_update", "toolCallId": "call_chat_1", "status": "completed"},
            })
            self.on_update({
                "sessionId": "s1",
                "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "已用聊天输入继续"}},
            })
            return {"stopReason": "end_turn"}

    def on_event(event):
        if event.get("type") == "runtime_notice" and event.get("stage") == "user_interaction_created":
            notice = json.loads(event["message"])
            created_ids.append(notice["request_id"])
            queued_inputs.append("选 1")

    def consume_inputs():
        items = list(queued_inputs)
        queued_inputs.clear()
        return items

    req = SimpleNamespace(
        instruction="",
        consume_user_inputs=consume_inputs,
        input_envelope=None,
        acp_config=("antigravity", {}),
        cwd=str(tmp_path),
        graph_id="default",
        node_instance_id="ACP Agent",
        cancel_source=None,
    )
    client = FakeClient()
    events = HarnessEvents("acp_agent", "acp:native", on_event)
    result = run_acp_turn(
        client,
        "s1",
        "start",
        req,
        events,
        on_question=NodeQuestion(req, events, client.is_alive),
    )
    assert result.text == "已用聊天输入继续"
    assert sent_prompts == ["start", "选 1"]
    assert len(created_ids) == 1
    assert store.read_interaction_request(created_ids[0])["status"] == "cancelled"


def test_node_question_timeout_continues_with_default_options(tmp_path, monkeypatch):
    import src.harness.acp_question as acp_question_mod

    monkeypatch.setattr(store, "get_memories_root", lambda: tmp_path)
    now = [100.0]
    monkeypatch.setattr(acp_question_mod.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(acp_question_mod.time, "sleep", lambda _s: now.__setitem__(0, now[0] + 400.0))

    payload = {
        "questions": [
            {
                "is_multi_select": False,
                "options": ["方案 A", "(Recommended) 方案 B"],
                "question": "优先用哪个方案？",
            },
            {
                "is_multi_select": True,
                "options": ["出战宠", "携带栏全部宠物"],
                "question": "哪些宠物生效？",
            },
        ]
    }
    sent_prompts: list[str] = []
    emitted: list[dict] = []
    pending_snapshots: list[dict] = []

    class FakeClient:
        def __init__(self):
            self.on_update = None

        def is_alive(self):
            return True

        def request(self, method, params, **kwargs):
            assert method == "session/prompt"
            sent_prompts.append(params["prompt"][0]["text"])
            if len(sent_prompts) == 1:
                self.on_update({
                    "sessionId": "s1",
                    "update": {
                        "sessionUpdate": "tool_call",
                        "toolCallId": "call_timeout_1",
                        "name": "ask_question",
                        "status": "pending",
                        "title": "Run ask_question",
                        "rawInput": payload,
                    },
                })
                self.on_update({
                    "sessionId": "s1",
                    "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "请选择方案"}},
                })
                return {"stopReason": "end_turn"}
            self.on_update({
                "sessionId": "s1",
                "update": {
                    "sessionUpdate": "tool_call_update",
                    "toolCallId": "call_timeout_1",
                    "name": "ask_question",
                    "status": "completed",
                },
            })
            self.on_update({
                "sessionId": "s1",
                "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "已按默认选项继续完成"}},
            })
            return {"stopReason": "end_turn"}

    req = SimpleNamespace(
        instruction="",
        consume_user_inputs=None,
        input_envelope=None,
        acp_config=("antigravity", {}),
        cwd=str(tmp_path),
        graph_id="default",
        node_instance_id="ACP Agent",
        cancel_source=None,
    )
    client = FakeClient()
    events = HarnessEvents("acp_agent", "acp:native", emitted.append)
    result = run_acp_turn(
        client,
        "s1",
        "开始执行",
        req,
        events,
        on_question=NodeQuestion(req, events, client.is_alive),
        on_pending_tools_update=lambda tools: pending_snapshots.append(dict(tools)),
    )
    assert result.text == "已按默认选项继续完成"
    assert len(sent_prompts) == 2
    assert "等待用户选择超时，以下按默认选项继续" in sent_prompts[1]
    assert "[2] (Recommended) 方案 B" in sent_prompts[1]
    assert "[1] 出战宠" in sent_prompts[1]
    assert pending_snapshots[-1] == {}

    expired_notices = [
        json.loads(ev["message"])
        for ev in emitted
        if ev.get("type") == "runtime_notice" and ev.get("stage") == "user_interaction_expired"
    ]
    assert len(expired_notices) == 1
    saved = store.read_interaction_request(expired_notices[0]["request_id"])
    assert saved["status"] == "expired"
    assert saved["response"]["default_applied"] is True
    assert saved["response"]["values"]["q_1"] == "2"
    assert saved["response"]["values"]["q_2"] == ["1"]


def test_node_question_timeout_ends_turn_when_free_text_has_no_default(tmp_path, monkeypatch):
    import src.harness.acp_question as acp_question_mod

    monkeypatch.setattr(store, "get_memories_root", lambda: tmp_path)
    now = [100.0]
    monkeypatch.setattr(acp_question_mod.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(acp_question_mod.time, "sleep", lambda _s: now.__setitem__(0, now[0] + 400.0))

    sent_prompts: list[str] = []

    class FakeClient:
        def __init__(self):
            self.on_update = None

        def is_alive(self):
            return True

        def request(self, method, params, **kwargs):
            sent_prompts.append(params["prompt"][0]["text"])
            self.on_update({
                "sessionId": "s1",
                "update": {
                    "sessionUpdate": "tool_call",
                    "toolCallId": "call_free_1",
                    "name": "ask_question",
                    "status": "pending",
                    "title": "Run ask_question",
                    "rawInput": {"questions": [{"question": "请输入你的自定义分支名", "options": []}]},
                },
            })
            self.on_update({
                "sessionId": "s1",
                "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "请回复分支名"}},
            })
            return {"stopReason": "end_turn"}

    req = SimpleNamespace(
        instruction="",
        consume_user_inputs=None,
        input_envelope=None,
        acp_config=("antigravity", {}),
        cwd=str(tmp_path),
        graph_id="default",
        node_instance_id="ACP Agent",
        cancel_source=None,
    )
    client = FakeClient()
    events = HarnessEvents("acp_agent", "acp:native", None)
    result = run_acp_turn(
        client,
        "s1",
        "开始",
        req,
        events,
        on_question=NodeQuestion(req, events, client.is_alive),
    )
    assert result.text == "请回复分支名"
    assert sent_prompts == ["开始"]
    expired = store.list_interaction_requests(status="expired")
    assert len(expired) == 1
    assert "default_applied" not in expired[0]["response"]


def test_node_question_timeout_preserves_concurrent_user_submission(tmp_path, monkeypatch):
    import src.harness.acp_question as acp_question_mod

    monkeypatch.setattr(store, "get_memories_root", lambda: tmp_path)
    now = [100.0]
    monkeypatch.setattr(acp_question_mod.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(acp_question_mod.time, "sleep", lambda _s: now.__setitem__(0, now[0] + 400.0))

    original_close = acp_question_mod.close_pending_interaction

    def racing_close(request_id, reason, **kwargs):
        store.submit_interaction_response(
            request_id,
            {"values": {"q_1": "2", "q_2": ["2"], "custom_note": "用户抢先提交"}, "files": {}},
            "submitted",
        )
        return original_close(request_id, reason, **kwargs)

    monkeypatch.setattr(acp_question_mod, "close_pending_interaction", racing_close)
    req = SimpleNamespace(
        acp_config=("antigravity", {}),
        cwd=str(tmp_path),
        graph_id="default",
        node_instance_id="ACP Agent",
        cancel_source=None,
    )
    events = HarnessEvents("acp_agent", "acp:native", None)
    question = NodeQuestion(req, events, lambda: True)
    answer = question({"c1": {"name": "ask_question", "arguments": QUESTIONS_PAYLOAD}}, lambda: False)
    assert answer is not None
    assert "等待用户选择超时" not in answer
    assert "[2] 方案 B" in answer
    assert "用户抢先提交" in answer


def test_node_question_elicit_timeout_applies_choice_defaults_but_fails_closed_for_unsafe_forms(tmp_path, monkeypatch):
    import src.harness.acp_question as acp_question_mod

    monkeypatch.setattr(store, "get_memories_root", lambda: tmp_path)
    now = [100.0]
    monkeypatch.setattr(acp_question_mod.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(acp_question_mod.time, "sleep", lambda _s: now.__setitem__(0, now[0] + 400.0))

    req = SimpleNamespace(
        acp_config=("agentpark", {}),
        cwd=str(tmp_path),
        graph_id="default",
        node_instance_id="ACP Agent",
        cancel_source=None,
    )
    events = HarnessEvents("acp_agent", "acp:native", None)
    question = NodeQuestion(req, events, lambda: True)

    choice_res = question.elicit(
        {
            "mode": "form",
            "message": "请选择方案",
            "requestedSchema": {
                "type": "object",
                "properties": {
                    "q_1": {
                        "type": "string",
                        "title": "方案",
                        "default": "2",
                        "oneOf": [{"const": "1", "title": "方案 1"}, {"const": "2", "title": "方案 2"}],
                    },
                    "custom_note": {"type": "string", "title": "备注"},
                },
                "required": ["q_1"],
            },
        },
        lambda: False,
    )
    assert choice_res == {"action": "accept", "content": {"q_1": "2", "custom_note": ""}}

    unsafe_res = question.elicit(
        {
            "mode": "form",
            "message": "确认删除数据库？",
            "requestedSchema": {
                "type": "object",
                "properties": {"confirm": {"type": "boolean", "title": "确认", "default": False}},
                "required": ["confirm"],
            },
        },
        lambda: False,
    )
    assert unsafe_res == {"action": "cancel"}
