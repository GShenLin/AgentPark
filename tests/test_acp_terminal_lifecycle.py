"""ACP terminal calls can outlive a prompt, independent of the target and tool name."""
import json
import os
import sys
from types import SimpleNamespace

import pytest

from src.harness.acp_client import AcpClient
from src.harness.acp_host import AcpHostCapabilities
from src.harness.acp_session_state import AcpSessionState, load_session_meta, normalize_pending_tools
from src.harness.acp_turn import run_acp_turn
from src.harness.adapters import deepseek_harness, gemini_cli, minimax_code, opencode
from src.harness.events import HarnessEvents


COMMAND = {
    "sessionUpdate": "tool_call", "name": "exec_command", "kind": "execute",
    "title": "Start-Sleep", "toolCallId": "exec-1", "status": "in_progress",
    "rawInput": {"command": "Start-Sleep -Seconds 20", "cwd": "C:/work"},
    "content": [{"type": "terminal", "terminalId": "exec-1"}],
}
ANSWER = {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "Done"}}


class Client:
    is_broker_backed = True
    broker_acked_seq = 0
    applied_seq = 0

    def __init__(self):
        self.pending = {}
        self.commits = []
        self.calls = {}
        self.resumed = {}

    def request(self, method, params, *, on_checkpoint):
        assert method == "session/prompt"
        for update in self.updates:
            self.on_update({"sessionId": params["sessionId"], "update": update})
            self.applied_seq += 256
            on_checkpoint()
        return {"stopReason": "end_turn"}

    def publish(self, pending):
        self.pending = normalize_pending_tools(pending)

    def commit_broker_progress(self):
        self.commits.append(self.pending)
        self.broker_acked_seq = self.applied_seq

    def turn(self, *updates, target="custom_agent"):
        self.updates = updates
        self.emitted = []
        return run_acp_turn(
            self, "s", "test", SimpleNamespace(instruction=""),
            HarnessEvents("acp_agent", target, self.emitted.append),
            target_id=target, tool_calls=self.calls, resumed_tools=self.resumed,
            pending_tools=self.pending, on_pending_tools_update=self.publish,
            on_question=lambda *_: pytest.fail("A terminal is not a user question"),
        )


@pytest.mark.parametrize("status,code", [("completed", 0), ("failed", -1)])
@pytest.mark.parametrize("target,name,tid", [
    ("codex_acp", "exec_command", "exec-1"),
    ("opencode", "shell", "terminal-42"),
    ("custom_agent", "build", "tty-3"),
])
def test_terminal_outlives_prompt_and_reports_exit_once(status, code, target, name, tid):
    client = Client()
    command = {**COMMAND, "name": name, "content": [{"type": "terminal", "terminalId": tid}]}
    assert client.turn(command, ANSWER, target=target).text == "Done"
    pending = {"exec-1": {
        "name": name, "arguments": COMMAND["rawInput"], "background": True, "terminal_ids": [tid],
    }}
    assert client.commits[0] == client.commits[-1] == pending
    end, = [e for e in client.emitted if e["type"] == "tool_call_end"]
    assert end["status"] == "running"
    assert len([e for e in client.emitted if e["type"] == "node_assistant_message_committed"]) == 1
    client.turn(ANSWER, target=target)
    assert client.pending == pending

    exit_update = {
        "sessionUpdate": "tool_call_update", "toolCallId": "exec-1", "status": status,
        "_meta": {"terminal_exit": {"terminal_id": tid, "exit_code": code, "signal": None}},
    }
    result = client.turn(exit_update, exit_update, ANSWER, target=target)
    assert client.pending == client.commits[-1] == {}
    end, = [e for e in client.emitted if e["type"] == "tool_call_end"]
    assert end["call_id"] == "exec-1:resumed"
    assert end["status"] == status
    assert ("error" in end) == (status == "failed")
    assert json.loads(end["result_preview"])["terminal_exit"]["exit_code"] == code
    assert result.metadata["response_metadata"]["runtime_tool_calls"] == [end]


@pytest.mark.parametrize("content", [[], [{"type": "content", "content": {"type": "text", "text": "running"}}]])
def test_unbound_execution_cannot_suspend(content):
    with pytest.raises(ValueError, match="unfinished tool calls"):
        Client().turn({**COMMAND, "content": content}, ANSWER, target="codex_acp")


@pytest.mark.parametrize("tid", ["", " ", 42, None])
def test_rejects_invalid_terminal_id(tid):
    with pytest.raises(ValueError, match="terminal IDs"):
        Client().turn({**COMMAND, "content": [{"type": "terminal", "terminalId": tid}]}, ANSWER)


def test_terminal_requires_a_reply_and_does_not_hide_another_unfinished_call():
    with pytest.raises(ValueError, match="unfinished tool calls"):
        Client().turn(COMMAND)
    with pytest.raises(ValueError, match="unfinished tool calls"):
        Client().turn(COMMAND, {**COMMAND, "toolCallId": "other", "name": "edit", "content": []}, ANSWER)


def test_terminal_binding_added_in_update_survives_disk_restore(tmp_path):
    client = Client()
    client.turn(
        {"sessionUpdate": "tool_call", "toolCallId": "c", "title": "Build", "status": "pending"},
        {"sessionUpdate": "tool_call_update", "toolCallId": "c", "status": "in_progress",
         "content": [{"type": "terminal", "terminalId": "term"}]},
        ANSWER,
    )
    AcpSessionState("custom_agent", "s", pending_tools=client.pending).save(tmp_path)
    restored = Client()
    restored.pending = load_session_meta(tmp_path)["pending_tools"]
    assert restored.pending["c"]["terminal_ids"] == ["term"]
    result = restored.turn(
        {"sessionUpdate": "tool_call_update", "toolCallId": "c", "status": "completed",
         "rawOutput": "build succeeded", "content": [],
         "_meta": {"terminal_exit": {"terminal_id": "term", "exit_code": 0}}},
        ANSWER,
    )
    assert not restored.pending
    end, = result.metadata["response_metadata"]["runtime_tool_calls"]
    assert json.loads(end["result_preview"]) == {
        "terminal_exit": {"terminal_id": "term", "exit_code": 0}, "output": "build succeeded",
    }


def test_in_progress_content_replacement_removes_binding():
    with pytest.raises(ValueError, match="unfinished tool calls"):
        Client().turn(COMMAND, {"sessionUpdate": "tool_call_update", "toolCallId": "exec-1", "content": []}, ANSWER)


@pytest.mark.parametrize("module", [deepseek_harness, gemini_cli, minimax_code, opencode])
def test_dedicated_adapter_retains_terminals_only_for_the_live_child(module):
    adapter = module.Adapter()
    adapter.client = Client()
    adapter.session_id = "s"
    request = SimpleNamespace(instruction="")

    def turn(*updates):
        adapter.client.updates = [*updates, ANSWER]
        return adapter.turn("test", request, HarnessEvents(adapter.harness_id, "test", None))

    command = {**COMMAND, "name": "shell", "content": [{"type": "terminal", "terminalId": "term"}]}
    exit_update = {
        "sessionUpdate": "tool_call_update", "toolCallId": "exec-1",
        "status": "completed", "rawOutput": "finished",
    }
    assert turn(command).text == "Done"
    assert turn().text == "Done"
    end, = turn(exit_update).metadata["response_metadata"]["runtime_tool_calls"]
    assert (end["status"], end["result_preview"]) == ("completed", "finished")
    turn(command)
    adapter.client = Client()
    adapter.session_id = "s"
    with pytest.raises(ValueError, match="no active call"):
        turn(exit_update)


def test_acp_host_terminal_across_two_jsonrpc_prompts(tmp_path):
    """Use real terminal RPCs and a local ACP peer with no vendor metadata or tool name."""
    source = """import json, sys
def send(**fields):
    print(json.dumps({"jsonrpc": "2.0", **fields}))
def rpc(method, **params):
    send(method=method, id=method, params={"sessionId": "s", **params})
    return json.loads(input())["result"]
def update(**fields):
    send(method="session/update", params={"sessionId": "s", "update": fields})
def answer(request, text):
    update(sessionUpdate="agent_message_chunk", content={"type": "text", "text": text})
    send(id=request["id"], result={"stopReason": "end_turn"})
first = json.loads(input())
code = "from pathlib import Path; import time; " + (
    "next(i for i in range(300) if Path('finish').exists() or time.sleep(0.05))"
)
tid = rpc("terminal/create", command=sys.executable, args=["-c", code])["terminalId"]
update(sessionUpdate="tool_call", toolCallId="build", title="Build", status="in_progress")
update(sessionUpdate="tool_call_update", toolCallId="build", content=[{"type": "terminal", "terminalId": tid}])
answer(first, "Started")
second = json.loads(input())
status = rpc("terminal/wait_for_exit", terminalId=tid)
rpc("terminal/release", terminalId=tid)
update(sessionUpdate="tool_call_update", toolCallId="build", status="completed", rawOutput=status)
answer(second, "Finished")
"""
    host = AcpHostCapabilities(tmp_path)
    client = AcpClient(
        [sys.executable, "-u", "-c", source], cwd=str(tmp_path), env=os.environ.copy(),
        on_update=lambda _: None, on_client_request=host.handle_request, on_close=host.close,
    )
    published = []

    def turn():
        return run_acp_turn(
            client, "s", "test", SimpleNamespace(instruction=""), HarnessEvents("acp_agent", "local", None),
            pending_tools=published[-1] if published else {}, on_pending_tools_update=published.append,
        )

    try:
        assert turn().text == "Started"
        tid, = published[-1]["build"]["terminal_ids"]
        assert tid != "build"
        assert "exitStatus" not in host.handle_request("terminal/output", {"terminalId": tid})
        (tmp_path / "finish").touch()
        result = turn()
        assert result.text == "Finished" and published[-1] == {}
        end, = result.metadata["response_metadata"]["runtime_tool_calls"]
        assert end["status"] == "completed"
        assert json.loads(end["result_preview"])["exitCode"] == 0
    finally:
        client.close()
