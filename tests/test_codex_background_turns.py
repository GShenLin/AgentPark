import pytest

from nodes.codex_node.runtime.turn_collector import CodexTurnCollector
from src.runtime_cancellation import CancellationRequested


def event(method, *, turn_id="root", **params):
    return {"method": method, "params": {"threadId": "parent", "turnId": turn_id, **params}}


def completed(ident="root", status="completed"):
    return event("turn/completed", turn_id=ident, turn={"id": ident, "status": status})


def test_native_background_turn_waits_for_child_and_matching_root_continuation():
    collector = CodexTurnCollector("parent", "root", RuntimeError)
    collector.handle(event("item/completed", item={"type": "subAgentActivity", "kind": "started", "agentThreadId": "child"}), interrupted=False)
    collector.handle(event("item/agentMessage/delta", delta="waiting"), interrupted=False)
    assert collector.handle(completed(), interrupted=False) is None
    assert not collector.accepts(event("turn/started", turn_id="foreign", turn={"id": "foreign", "rootTurnId": "different"}))
    assert not collector.accepts({"method": "item/completed", "params": {"threadId": "child"}})
    follow = event("turn/started", turn_id="follow", turn={"id": "follow", "rootTurnId": "root"})
    assert collector.accepts(follow)
    collector.handle(event("item/completed", turn_id="follow", item={"type": "subAgentActivity", "kind": "completed", "agentThreadId": "child"}), interrupted=False)
    collector.handle(event("rawResponseItem/completed", turn_id="follow", item={"type": "agent_message"}), interrupted=False)
    collector.handle(event("item/agentMessage/delta", turn_id="follow", delta="summary"), interrupted=False)
    assert collector.handle(completed("follow"), interrupted=False) == "summary"


def test_completed_child_resumes_native_mailbox_once_without_new_user_input():
    collector = CodexTurnCollector("parent", "root", RuntimeError)
    collector.children.add("child")
    collector.active_turn = None
    notice = event("item/completed", item={"type": "subAgentActivity", "kind": "completed", "agentThreadId": "child"})
    collector.handle(notice, interrupted=False)
    calls = []
    class Client:
        def request(self, method, params, **kwargs):
            calls.append((method, params))
            return {"turn": {"id": "follow"}}
    collector.resume_ready(Client())
    collector.handle(notice, interrupted=False)
    collector.resume_ready(Client())
    assert len(calls) == 1
    assert calls[0][1] == {"threadId": "parent", "input": [], "rootTurnId": "root",
        "parentTurnId": "root", "turnTrigger": "subagent_completion"}
    assert collector.handle(completed("follow"), interrupted=False) == ""


def test_cancel_idle_parent_interrupts_only_its_live_children():
    collector = CodexTurnCollector("parent", "root", RuntimeError)
    collector.children.add("child")
    collector.active_turn = None
    calls = []
    class Client:
        def read_thread(self, ident):
            assert ident == "child"
            return {"turns": [{"id": "old", "status": "completed"}, {"id": "live", "status": "inProgress"}]}
        def request(self, method, params, **kwargs):
            calls.append((method, params))
    collector.interrupt(Client())
    assert calls == [("turn/interrupt", {"threadId": "child", "turnId": "live"})]


@pytest.mark.parametrize("status,error", [("failed", RuntimeError), ("interrupted", CancellationRequested), ("unknown", RuntimeError)])
def test_terminal_failures_are_not_successful_summaries(status, error):
    collector = CodexTurnCollector("parent", "root", RuntimeError)
    with pytest.raises(error):
        collector.handle(completed(status=status), interrupted=False)
