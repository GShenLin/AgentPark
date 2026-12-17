"""Tests for ACP cross-turn pending tool suspension and resumption."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from src.harness.acp_events import AcpEvents
from src.harness.acp_session_state import normalize_pending_tools
from src.harness.acp_turn import run_acp_turn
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


def test_acp_background_daemon_tool_settles_on_end_turn_and_persists_across_turns():
    daemon_args = {
        "CommandLine": "Start-Process UnrealEditor.exe -Wait",
        "IsDaemon": True,
        "WaitMsBeforeAsync": 2000,
    }
    turn1_emitted: list[dict] = []
    events1 = HarnessEvents("acp_agent", "acp:native", turn1_emitted.append)
    parser1 = AcpEvents(events1)
    parser1.bind("s1")
    parser1.handle({
        "sessionId": "s1",
        "update": {
            "sessionUpdate": "tool_call",
            "toolCallId": "call_daemon",
            "name": "run_command",
            "status": "in_progress",
            "title": "Launch game daemon",
            "rawInput": daemon_args,
        },
    })
    parser1.handle({
        "sessionId": "s1",
        "update": {
            "sessionUpdate": "agent_message_chunk",
            "content": {"type": "text", "text": "游戏已在后台全屏启动。"},
        },
    })

    assert parser1.has_suspendable_pending_tools() is True
    assert parser1.has_pending_question_tools() is False
    assert parser1.has_unfinished_tools() is False

    result1 = parser1.finish({"stopReason": "end_turn"})
    assert result1.text == "游戏已在后台全屏启动。"
    assert parser1.suspended_tools == {
        "call_daemon": {"name": "run_command", "arguments": daemon_args, "background": True}
    }
    assert normalize_pending_tools(parser1.suspended_tools) == parser1.suspended_tools
    end_events = [e for e in turn1_emitted if e.get("type") == "tool_call_end"]
    assert len(end_events) == 1
    assert end_events[0]["call_id"] == "call_daemon"
    assert end_events[0]["status"] == "running"
    assert end_events[0]["result_preview"] == AcpEvents.BACKGROUND_RUNNING_MESSAGE

    # Turn 2: daemon stays alive in background with no updates in this turn
    events2 = HarnessEvents("acp_agent", "acp:native", None)
    parser2 = AcpEvents(events2, pending_tools=parser1.suspended_tools)
    parser2.bind("s1")
    parser2.handle({
        "sessionId": "s1",
        "update": {
            "sessionUpdate": "agent_message_chunk",
            "content": {"type": "text", "text": "已查看日志，游戏仍在运行。"},
        },
    })
    assert parser2.has_unfinished_tools() is False
    result2 = parser2.finish({"stopReason": "end_turn"})
    assert result2.text == "已查看日志，游戏仍在运行。"
    assert parser2.suspended_tools == parser1.suspended_tools

    # Turn 3: daemon finally exits and emits completed update
    events3 = HarnessEvents("acp_agent", "acp:native", None)
    parser3 = AcpEvents(events3, pending_tools=parser2.suspended_tools)
    parser3.bind("s1")
    parser3.handle({
        "sessionId": "s1",
        "update": {
            "sessionUpdate": "tool_call_update",
            "toolCallId": "call_daemon",
            "status": "completed",
            "rawOutput": "Game exited with code 0.",
        },
    })
    parser3.handle({
        "sessionId": "s1",
        "update": {
            "sessionUpdate": "agent_message_chunk",
            "content": {"type": "text", "text": "游戏进程已退出。"},
        },
    })
    result3 = parser3.finish({"stopReason": "end_turn"})
    assert result3.text == "游戏进程已退出。"
    assert parser3.suspended_tools == {}


def test_acp_turn_does_not_prompt_question_for_background_daemon():
    daemon_args = {"CommandLine": "dev-server", "IsDaemon": True, "WaitMsBeforeAsync": 1000}

    class FakeClient:
        def request(self, method, params, **kwargs):
            assert method == "session/prompt"
            self.on_update({
                "sessionId": "s1",
                "update": {
                    "sessionUpdate": "tool_call",
                    "toolCallId": "call_bg",
                    "name": "run_command",
                    "status": "in_progress",
                    "title": "Run dev server",
                    "rawInput": daemon_args,
                },
            })
            self.on_update({
                "sessionId": "s1",
                "update": {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": "Server started in background."},
                },
            })
            return {"stopReason": "end_turn"}

    published: list[dict] = []

    def fail_on_question(*_args, **_kwargs):
        raise AssertionError("on_question should not be invoked for background daemon tools")

    result = run_acp_turn(
        FakeClient(),
        "s1",
        "Start server",
        SimpleNamespace(instruction=""),
        HarnessEvents("acp_agent", "acp:native", None),
        on_question=fail_on_question,
        on_pending_tools_update=published.append,
        target_id="antigravity",
    )
    assert result.text == "Server started in background."
    assert published == [{"call_bg": {"name": "run_command", "arguments": daemon_args, "background": True}}]


def test_acp_live_cancel_keeps_resumed_daemon_for_late_update_in_reprompt():
    daemon_a = {"CommandLine": "daemon-a", "IsDaemon": True, "WaitMsBeforeAsync": 1000}
    daemon_b = {"CommandLine": "daemon-b", "IsDaemon": True, "WaitMsBeforeAsync": 1000}
    pending_tools = {
        "call_a": {"name": "run_command", "arguments": daemon_a, "background": True},
        "call_b": {"name": "run_command", "arguments": daemon_b, "background": True},
    }

    class CancelAndLateAmendClient:
        def __init__(self):
            self.turn = 0
            self.cancelled = False

        def notify(self, method, params):
            if method == "session/cancel":
                self.cancelled = True

        def request(self, method, params, **kwargs):
            assert method == "session/prompt"
            self.turn += 1
            on_poll = kwargs.get("on_poll")
            if self.turn == 1:
                assert on_poll is not None and on_poll() is True
                assert self.cancelled is True
                # Daemon A fails during cancel with empty output first.
                self.on_update({
                    "sessionId": "s1",
                    "update": {
                        "sessionUpdate": "tool_call_update",
                        "toolCallId": "call_a",
                        "status": "failed",
                    },
                })
                return {"stopReason": "cancelled"}
            # Reprompt iteration receives late rawOutput amendment for already-failed call_a.
            self.on_update({
                "sessionId": "s1",
                "update": {
                    "sessionUpdate": "tool_call_update",
                    "toolCallId": "call_a",
                    "rawOutput": "Command was terminated by signal or canceled.",
                },
            })
            self.on_update({
                "sessionId": "s1",
                "update": {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": "已暂停。"},
                },
            })
            return {"stopReason": "end_turn"}

    queued = iter([["先停一下"], [], []])
    published: list[dict] = []
    emitted: list[dict] = []
    resumed_tools: dict[str, dict] = {}
    tool_calls: dict[str, dict] = {}

    result = run_acp_turn(
        CancelAndLateAmendClient(),
        "s1",
        "Check logs",
        SimpleNamespace(instruction="", consume_user_inputs=lambda: next(queued, [])),
        HarnessEvents("acp_agent", "acp:native", emitted.append),
        pending_tools=pending_tools,
        on_pending_tools_update=published.append,
        target_id="antigravity",
        tool_calls=tool_calls,
        resumed_tools=resumed_tools,
    )

    assert result.text == "已暂停。"
    # Daemon B stayed alive and was preserved; failed daemon A was removed from pending_tools.
    assert published[-1] == {"call_b": {"name": "run_command", "arguments": daemon_b, "background": True}}
    # Late rawOutput amended the resumed failure summary without emitting a duplicate tool_call_end.
    resumed_ends = [e for e in emitted if e.get("type") == "tool_call_end" and e.get("call_id") == "call_a:resumed"]
    assert len(resumed_ends) == 1
    amended = [c for c in result.metadata["response_metadata"]["runtime_tool_calls"] if c["call_id"] == "call_a:resumed"]
    assert len(amended) == 1
    assert amended[0]["error"] == "Command was terminated by signal or canceled."

    # Even in a subsequent turn with a fresh HarnessEvents, another late amendment for call_a does not crash.
    next_events = HarnessEvents("acp_agent", "acp:native", None)
    next_parser = AcpEvents(next_events, pending_tools=published[-1], tool_calls=tool_calls, resumed_tools=resumed_tools)
    next_parser.bind("s1")
    next_parser.handle({
        "sessionId": "s1",
        "update": {
            "sessionUpdate": "tool_call_update",
            "toolCallId": "call_a",
            "rawOutput": "Late cleanup output.",
        },
    })
    next_parser.handle({
        "sessionId": "s1",
        "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "继续。"}},
    })
    assert next_parser.finish({"stopReason": "end_turn"}).text == "继续。"
