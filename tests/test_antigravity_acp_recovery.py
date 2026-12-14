"""Antigravity reports some provider failures as assistant text and end_turn."""
from types import SimpleNamespace

import pytest

from src.harness.acp_turn import run_acp_turn
from src.harness.events import HarnessEvents


WARNING = "\n⚠ NOT_FOUND (code 404): Requested entity was not found.\n"


class AntigravityClient:
    def __init__(self, *responses):
        self.responses = iter(responses)
        self.prompts = []

    def request(self, method, params, **kwargs):
        assert method == "session/prompt"
        assert params["sessionId"] == "session"
        self.prompts.append(params["prompt"])
        for update in next(self.responses):
            self.on_update({"sessionId": "session", "update": update})
        return {"stopReason": "end_turn"}


def text(value):
    return {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": value}}


def tool(call_id, *, finished):
    call = {"sessionUpdate": "tool_call", "toolCallId": call_id, "title": "Inspect workspace", "status": "in_progress"}
    if not finished:
        return [call]
    return [call, {"sessionUpdate": "tool_call_update", "toolCallId": call_id, "status": "completed"}]


def test_antigravity_continues_the_same_session_without_replaying_the_original_prompt():
    client = AntigravityClient([text("Inspecting"), *tool("finished", finished=True), text(WARNING[:18]), text(WARNING[18:])],
                               [text("Finished using the existing results.")])
    emitted = []
    events = HarnessEvents("acp_agent", "acp:native", emitted.append)

    result = run_acp_turn(client, "session", "Inspect the workspace", SimpleNamespace(instruction=""), events,
                          target_id="antigravity")

    assert result.text == "Finished using the existing results."
    assert len(client.prompts) == 2
    assert client.prompts[0][0]["text"] == "Inspect the workspace"
    assert "existing results of completed tool calls" in client.prompts[1][0]["text"]
    assert [event["call_id"] for event in emitted if event["type"] == "tool_call_end"] == ["finished"]
    committed = [event["text"] for event in emitted if event["type"] == "node_assistant_message_committed"]
    assert committed == ["Inspecting", result.text]


@pytest.mark.parametrize(
    "responses,error,expected_prompts",
    [
        ([[text(WARNING)]], "provider error.*404", 1),
        ([[*tool("first", finished=True), *tool("active", finished=False), text(WARNING)]], "unfinished tool calls", 1),
        ([[*tool("first", finished=True), text(WARNING)], [*tool("second", finished=True), text(WARNING)]],
         "persisted after one continuation", 2),
    ],
)
def test_antigravity_raises_instead_of_persisting_the_warning_as_a_reply(responses, error, expected_prompts):
    client = AntigravityClient(*responses)
    emitted = []
    with pytest.raises(RuntimeError, match=error):
        run_acp_turn(client, "session", "Inspect the workspace", SimpleNamespace(instruction=""),
                     HarnessEvents("acp_agent", "acp:native", emitted.append), target_id="antigravity")

    assert len(client.prompts) == expected_prompts
    assert not [event for event in emitted if event["type"] in {"node_assistant_message_committed", "node_message_done"}]


def test_other_acp_targets_can_return_the_same_text_as_ordinary_content():
    client = AntigravityClient([text(WARNING)])
    result = run_acp_turn(client, "session", "Quote the warning", SimpleNamespace(instruction=""),
                          HarnessEvents("acp_agent", "acp:native", None), target_id="opencode")
    assert result.text == WARNING


def test_new_input_takes_priority_over_automatic_continuation():
    client = AntigravityClient([*tool("finished", finished=True), text(WARNING)], [text("Answered the new request.")])
    pending = iter([["Use this new instruction"], []])
    request = SimpleNamespace(instruction="", consume_user_inputs=lambda: next(pending, []))

    result = run_acp_turn(client, "session", "Inspect the workspace", request,
                          HarnessEvents("acp_agent", "acp:native", None), target_id="antigravity")

    assert result.text == "Answered the new request."
    assert [prompt[0]["text"] for prompt in client.prompts] == ["Inspect the workspace", "Use this new instruction"]
