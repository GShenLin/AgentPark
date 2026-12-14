"""Tests for ACP cross-turn pending tool suspension and resumption."""
from __future__ import annotations

import pytest

from src.harness.acp_events import AcpEvents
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


def test_acp_pending_tool_suspends_on_end_turn_and_resumes_next_turn():
    turn1_emitted: list[dict] = []
    events1 = HarnessEvents("acp_agent", "acp:native", turn1_emitted.append)
    parser1 = AcpEvents(events1)
    parser1.bind("s1")
    parser1.handle({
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
    parser1.handle({
        "sessionId": "s1",
        "update": {
            "sessionUpdate": "tool_call_update",
            "toolCallId": "call_q1",
            "name": "ask_question",
            "status": "pending",
            "rawInput": QUESTIONS_PAYLOAD,
        },
    })
    parser1.handle({
        "sessionId": "s1",
        "update": {
            "sessionUpdate": "agent_message_chunk",
            "content": {"type": "text", "text": "\n职业卡级时如何处理经验广播？\n- [1] (Recommended) 方案 A\n- [2] 方案 B\n"},
        },
    })

    result1 = parser1.finish({"stopReason": "end_turn"})
    assert "方案 A" in result1.text
    assert "call_q1" in parser1.suspended_tools
    assert parser1.suspended_tools["call_q1"]["name"] == "ask_question"
    end_events = [e for e in turn1_emitted if e.get("type") == "tool_call_end"]
    assert len(end_events) == 1
    assert end_events[0]["call_id"] == "call_q1"
    assert end_events[0]["status"] == "pending"
    assert end_events[0]["result_preview"] == AcpEvents.PENDING_USER_REPLY_MESSAGE
    committed = [e for e in turn1_emitted if e.get("type") == "node_assistant_message_committed"]
    assert len(committed) == 1

    # Turn 2: Antigravity resumes the same toolCallId via tool_call_update (in_progress -> completed)
    turn2_emitted: list[dict] = []
    events2 = HarnessEvents("acp_agent", "acp:native", turn2_emitted.append)
    parser2 = AcpEvents(events2, pending_tools=parser1.suspended_tools)
    parser2.bind("s1")
    parser2.handle({
        "sessionId": "s1",
        "update": {
            "sessionUpdate": "tool_call_update",
            "toolCallId": "call_q1",
            "name": "ask_question",
            "status": "in_progress",
            "rawInput": QUESTIONS_PAYLOAD,
        },
    })
    parser2.handle({
        "sessionId": "s1",
        "update": {
            "sessionUpdate": "tool_call_update",
            "toolCallId": "call_q1",
            "name": "ask_question",
            "status": "completed",
            "rawInput": QUESTIONS_PAYLOAD,
        },
    })
    parser2.handle({
        "sessionId": "s1",
        "update": {
            "sessionUpdate": "agent_message_chunk",
            "content": {"type": "text", "text": "已按方案 A 继续实施。"},
        },
    })
    result2 = parser2.finish({"stopReason": "end_turn"})
    assert result2.text == "已按方案 A 继续实施。"
    assert parser2.suspended_tools == {}
    assert not [e for e in turn2_emitted if e.get("type") == "tool_call_end"]


def test_acp_resumed_tool_direct_complete_and_failure_reporting():
    events_ok = HarnessEvents("acp_agent", "acp:native", None)
    parser_ok = AcpEvents(events_ok, pending_tools={"call_q2": {"name": "ask_question", "arguments": QUESTIONS_PAYLOAD}})
    parser_ok.bind("s1")
    parser_ok.handle({
        "sessionId": "s1",
        "update": {
            "sessionUpdate": "tool_call_update",
            "toolCallId": "call_q2",
            "status": "completed",
        },
    })
    parser_ok.handle({
        "sessionId": "s1",
        "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "Done"}},
    })
    assert parser_ok.finish({"stopReason": "end_turn"}).text == "Done"

    emitted_fail: list[dict] = []
    events_fail = HarnessEvents("acp_agent", "acp:native", emitted_fail.append)
    parser_fail = AcpEvents(events_fail, pending_tools={"call_q3": {"name": "ask_question", "arguments": QUESTIONS_PAYLOAD}})
    parser_fail.bind("s1")
    parser_fail.handle({
        "sessionId": "s1",
        "update": {
            "sessionUpdate": "tool_call_update",
            "toolCallId": "call_q3",
            "status": "failed",
            "rawOutput": "User input invalid",
        },
    })
    parser_fail.handle({
        "sessionId": "s1",
        "update": {"sessionUpdate": "tool_call_update", "toolCallId": "call_q3", "rawOutput": "Please choose one option"},
    })
    parser_fail.handle({
        "sessionId": "s1",
        "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "Failed"}},
    })
    failed = parser_fail.finish({"stopReason": "end_turn"})
    failed_ends = [e for e in emitted_fail if e.get("type") == "tool_call_end"]
    assert len(failed_ends) == 1
    assert failed_ends[0]["call_id"] == "call_q3:resumed"
    assert failed_ends[0]["status"] == "failed"
    assert "User input invalid" in failed_ends[0]["error"]
    amended, = failed.metadata["response_metadata"]["runtime_tool_calls"]
    assert amended["error"] == "Please choose one option"


def test_acp_in_progress_or_empty_pending_tool_still_fails_closed():
    events1 = HarnessEvents("acp_agent", "acp:native", None)
    parser1 = AcpEvents(events1)
    parser1.bind("s1")
    parser1.handle({
        "sessionId": "s1",
        "update": {
            "sessionUpdate": "tool_call",
            "toolCallId": "call_run",
            "name": "run_command",
            "status": "in_progress",
            "title": "Run command",
        },
    })
    parser1.handle({
        "sessionId": "s1",
        "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "partial"}},
    })
    with pytest.raises(ValueError, match="unfinished tool calls"):
        parser1.finish({"stopReason": "end_turn"})

    events2 = HarnessEvents("acp_agent", "acp:native", None)
    parser2 = AcpEvents(events2)
    parser2.bind("s1")
    parser2.handle({
        "sessionId": "s1",
        "update": {
            "sessionUpdate": "tool_call",
            "toolCallId": "call_q_empty",
            "name": "ask_question",
            "status": "pending",
            "title": "Run ask_question",
        },
    })
    with pytest.raises(ValueError, match="unfinished tool calls"):
        parser2.finish({"stopReason": "end_turn"})

    events3 = HarnessEvents("acp_agent", "acp:native", None)
    parser3 = AcpEvents(events3)
    parser3.bind("s1")
    with pytest.raises(ValueError, match="no active call"):
        parser3.handle({
            "sessionId": "s1",
            "update": {
                "sessionUpdate": "tool_call_update",
                "toolCallId": "unknown",
                "status": "completed",
            },
        })


@pytest.mark.parametrize("status", ["completed", "failed"])
def test_acp_late_result_updates_a_known_terminal_call_without_emitting_it_twice(status):
    emitted = []
    parser = AcpEvents(HarnessEvents("acp_agent", "acp:native", emitted.append))
    parser.bind("s1")

    def update(kind, **fields):
        parser.handle({"sessionId": "s1", "update": {"sessionUpdate": kind, **fields}})

    update("tool_call", toolCallId="call1", title="Run command", status="in_progress")
    update("tool_call_update", toolCallId="call1", status=status)
    update("tool_call_update", toolCallId="call1", status=status)
    update("tool_call_update", toolCallId="call1", rawOutput="result arrived separately")
    update("agent_message_chunk", content={"type": "text", "text": "Continued"})

    result = parser.finish({"stopReason": "end_turn"})

    assert result.text == "Continued"
    ends = [event for event in emitted if event.get("type") == "tool_call_end"]
    assert [event["call_id"] for event in ends] == ["call1"]
    call, = result.metadata["response_metadata"]["runtime_tool_calls"]
    assert call["status"] == status
    assert call["result_preview"] == "result arrived separately"
    assert call.get("error") == ("result arrived separately" if status == "failed" else None)
