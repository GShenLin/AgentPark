import asyncio
import json
from types import SimpleNamespace

import pytest

from src.harness.claude_sdk import ensure_sdk_on_path

ensure_sdk_on_path()
pytest.importorskip("claude_agent_sdk")
from claude_agent_sdk import ResultMessage, SystemMessage

from nodes.claude_node.runtime.active_turn import run_active_turn
from nodes.claude_node.runtime.live_bridge import ClaudeLiveBridge


def result(text):
    return ResultMessage(subtype="success", duration_ms=1, duration_api_ms=1,
        is_error=False, num_turns=1, session_id="session", result=text)


def task(subtype, **data):
    return SystemMessage(subtype=subtype, data={"task_id": "task-one", **data})


def run(messages):
    class Client:
        async def query(self, text):
            assert text == "start"
        async def receive_messages(self):
            for message in messages:
                yield message
    session = SimpleNamespace(client=Client(), session_id="session")
    events = []
    bridge = ClaudeLiveBridge(events.append)
    answer = asyncio.run(run_active_turn(session, "start", event_handler=bridge.handle, cancel_source=None))
    return answer, events


@pytest.mark.parametrize("terminal", [task("task_notification", status="completed"),
    task("task_updated", patch={"status": "completed"})])
def test_first_result_does_not_end_live_background_request(terminal):
    answer, events = run([task("task_started"), result("still working"),
        task("task_progress", description="checking"), terminal, result("final summary")])
    assert answer == "final summary"
    assert any(e["stage"] == "claude_task_progress" for e in events if e["type"] == "runtime_notice")


@pytest.mark.parametrize("status", ["failed", "stopped", "killed"])
def test_failed_tasks_are_not_reported_as_success(status):
    with pytest.raises(RuntimeError, match="did not complete"):
        run([task("task_started"), result("working"), task("task_updated", patch={"status": status})])


def test_eof_after_completion_is_not_the_earlier_progress_reply():
    with pytest.raises(RuntimeError, match="continuation result"):
        run([task("task_started"), result("working"), task("task_notification", status="completed")])


def test_eof_with_live_tasks_is_explicit_failure():
    with pytest.raises(RuntimeError, match="unfinished background"):
        run([task("task_started"), result("working")])


def test_synchronous_response_still_finishes():
    assert run([result("done")])[0] == "done"
