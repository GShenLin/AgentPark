"""Bridge protocol tests with a deterministic SDK double; real SDK coverage lives in smoke tests."""
from __future__ import annotations

import io
import json
import sys
import queue
from types import SimpleNamespace

import pytest

from src.harness.adapters import hermes_runner
from src.harness.adapters import hermes_completion
from src.harness.adapters import hermes_input
from src.harness.adapters import hermes_protocol


def invoke(tmp_path, monkeypatch, result, *, existing=None, flush_results=(True, True), rotated_session=None,
           end_reason=None, reasoning_effort="", deliveries=(), protocol_version=hermes_protocol.PROTOCOL_VERSION):
    if existing is not None:
        (tmp_path / "conversation.json").write_text(json.dumps(existing), encoding="utf-8")
    calls = []
    class Database:
        def __init__(self, *, db_path):
            self.path = db_path
            self.closed = False
            self.flushes = []
            self.reopened = []
        def get_session(self, session_id):
            return {"end_reason": end_reason} if existing else None
        def reopen_session(self, session_id):
            self.reopened.append(session_id)
        def close(self):
            self.closed = True

    flush_results = iter(flush_results)
    class Agent:
        def __init__(self, **kwargs):
            calls.append(kwargs)
            self.session_id = kwargs["session_id"]
            self.db = kwargs["session_db"]
        def _flush_messages_to_session_db(self, messages):
            assert not self.db.closed
            self.db.flushes.append(list(messages))
            return next(flush_results)
        def run_conversation(self, **kwargs):
            assert self._end_session_on_close is False
            assert not self.db.closed
            calls.append(kwargs)
            print("native diagnostics must not corrupt stdout")
            if rotated_session:
                self.session_id = rotated_session
            return result(**kwargs) if callable(result) else result
        def _drain_pending_steer(self):
            return None
        def close(self):
            assert not self.db.closed
            calls.append("closed")
    class Input:
        def __init__(self):
            self.lines = queue.Queue()
        def readline(self):
            return self.lines.get()
        def __iter__(self):
            return self
        def __next__(self):
            line = self.readline()
            if not line:
                raise StopIteration
            return line
    incoming = Input()
    class Output(io.StringIO):
        def write(self, text):
            count = super().write(text)
            if text.endswith("\n"):
                frame = json.loads(text)
                if frame["type"] == "input_barrier":
                    incoming.lines.put(json.dumps({"type": "input_settled"}) + "\n")
                elif frame["type"] in {"result", "error"}:
                    incoming.lines.put("")
            return count
    output = Output()
    monkeypatch.setitem(sys.modules, "run_agent", SimpleNamespace(AIAgent=Agent))
    monkeypatch.setitem(sys.modules, "hermes_state", SimpleNamespace(SessionDB=Database))
    pending = iter(deliveries)
    class Inbox:
        def __init__(self, db, session_id):
            self.db = db
        def bind(self, session_id):
            pass
        def take(self, on_wait, *, has_input):
            delivery = next(pending, None)
            if delivery:
                on_wait()
            return delivery
        def acknowledge(self, delivery):
            state = json.loads((tmp_path / "conversation.json").read_text(encoding="utf-8"))
            assert delivery.receipt in state["completion_receipts"]
            calls.append(("ack", delivery.receipt))
        def release(self, delivery):
            calls.append(("release", delivery.receipt))
    monkeypatch.setitem(sys.modules, "hermes_completion", SimpleNamespace(CompletionInbox=Inbox))
    monkeypatch.setitem(sys.modules, "hermes_input", hermes_input)
    monkeypatch.setitem(sys.modules, "hermes_protocol", hermes_protocol)
    initialize = {
        "type": "initialize", "protocol_version": protocol_version, "model": "selected", "base_url": "http://127.0.0.1/new-lease",
        "instruction": "node instruction", "state_dir": str(tmp_path),
        "reasoning_effort": reasoning_effort,
    }
    incoming.lines.put(json.dumps(initialize) + "\n")
    incoming.lines.put(json.dumps({"type": "turn", "text": "hello"}) + "\n")
    monkeypatch.setattr(sys, "stdin", incoming)
    monkeypatch.setattr(sys, "stdout", output)
    monkeypatch.setenv("AGENTPARK_HARNESS_TOKEN", "temporary-token")
    return output, calls


def frames(output):
    return [json.loads(line) for line in output.getvalue().splitlines()]


def terminal(output):
    return frames(output)[-1]


@pytest.mark.parametrize("version", [None, True, 0, hermes_protocol.PROTOCOL_VERSION + 1])
def test_runner_rejects_protocol_before_native_inference(tmp_path, monkeypatch, version):
    output, calls = invoke(tmp_path, monkeypatch, {}, protocol_version=version)
    with pytest.raises(SystemExit):
        hermes_runner.main()
    assert not calls
    assert "protocol mismatch" in terminal(output)["message"]
    assert not (tmp_path / "conversation.json").exists()


def test_runner_rebinds_endpoint_and_atomically_saves_history(tmp_path, monkeypatch):
    existing = {"schema": 1, "session_id": "prior-session", "messages": [{"role": "user", "content": "prior"}]}
    result = {"completed": True, "final_response": "done", "messages": [*existing["messages"], {"role": "assistant", "content": "done"}]}
    output, calls = invoke(tmp_path, monkeypatch, result, existing=existing)
    hermes_runner.main()
    message_id = terminal(output)["message_id"]
    assert frames(output) == [{"type": "ready", "protocol_version": hermes_protocol.PROTOCOL_VERSION},
                              {"type": "assistant_message", "id": message_id, "text": "done"},
                              {"type": "input_barrier"}, {"type": "result", "text": "done", "message_id": message_id}]
    assert calls[0]["session_id"] == "prior-session"
    assert calls[0]["base_url"].endswith("new-lease")
    assert calls[0]["model"] == "selected"
    assert calls[0]["api_key"] == "temporary-token"
    assert "run_budget_seconds" not in calls[0]
    assert calls[1]["conversation_history"] == existing["messages"]
    assert calls[-1] == "closed"
    db = calls[0]["session_db"]
    assert db.path == tmp_path / "home" / "state.db"
    assert db.flushes == [existing["messages"], result["messages"]]
    assert db.closed
    instruction = calls[0]["ephemeral_system_prompt"]
    assert instruction.startswith("node instruction\n\n")
    assert "excludes the current live session" in instruction
    state = json.loads((tmp_path / "conversation.json").read_text(encoding="utf-8"))
    assert state["messages"] == result["messages"]
    assert "temporary-token" not in json.dumps(state)


@pytest.mark.parametrize("effort", ["", "high", "max"])
def test_runner_passes_node_reasoning_effort_to_sdk(tmp_path, monkeypatch, effort):
    result = {"completed": True, "final_response": "done", "messages": []}
    output, calls = invoke(tmp_path, monkeypatch, result, reasoning_effort=effort)
    hermes_runner.main()
    assert calls[0]["reasoning_config"] == ({"enabled": True, "effort": effort} if effort else None)
    assert calls[0]["request_overrides"] == ({"reasoning": {"effort": effort}} if effort else None)


@pytest.mark.parametrize("failure", [
    {"completed": False, "failed": True, "error": "upstream error"},
    {"completed": False, "interrupted": True},
    {"completed": False, "turn_exit_reason": "budget_exhausted"},
    {"completed": True, "cleanup_errors": ["storage failure"]},
    {"completed": True, "messages": "invalid"},
])
def test_failed_turn_preserves_successful_conversation(tmp_path, monkeypatch, failure):
    existing = {"schema": 1, "session_id": "session", "messages": [{"role": "assistant", "content": "keep"}]}
    result = {"completed": True, "final_response": "partial", "messages": [], **failure}
    output, calls = invoke(tmp_path, monkeypatch, result, existing=existing)
    with pytest.raises(SystemExit) as error:
        hermes_runner.main()
    assert error.value.code == 1
    assert terminal(output)["type"] == "error"
    assert calls[-1] == "closed"
    assert calls[0]["session_db"].closed
    assert json.loads((tmp_path / "conversation.json").read_text(encoding="utf-8")) == existing


def test_corrupt_snapshot_is_not_silently_reset(tmp_path, monkeypatch):
    output, calls = invoke(tmp_path, monkeypatch, {}, existing={"messages": []})
    with pytest.raises(SystemExit):
        hermes_runner.main()
    assert not calls
    assert "Invalid Hermes conversation snapshot" in terminal(output)["message"]


@pytest.mark.parametrize("flush_results", [(False,), (True, False)])
def test_database_write_failure_is_reported_and_preserves_snapshot(tmp_path, monkeypatch, flush_results):
    existing = {"schema": 1, "session_id": "session", "messages": [{"role": "user", "content": "keep"}]}
    result = {"completed": True, "final_response": "done", "messages": [*existing["messages"],
                                                                            {"role": "assistant", "content": "done"}]}
    output, calls = invoke(tmp_path, monkeypatch, result, existing=existing, flush_results=flush_results)
    with pytest.raises(SystemExit):
        hermes_runner.main()
    assert "could not persist" in terminal(output)["message"]
    assert calls[-1] == "closed"
    assert calls[0]["session_db"].closed
    assert json.loads((tmp_path / "conversation.json").read_text(encoding="utf-8")) == existing
    if len(flush_results) == 1:
        assert len(calls) == 2  # Failure to restore history prevents inference.


def test_database_open_failure_never_starts_inference(tmp_path, monkeypatch):
    output, calls = invoke(tmp_path, monkeypatch, {})
    def unavailable(**kwargs):
        raise OSError("database unavailable")
    monkeypatch.setitem(sys.modules, "hermes_state", SimpleNamespace(SessionDB=unavailable))
    with pytest.raises(SystemExit):
        hermes_runner.main()
    assert not calls
    assert "database unavailable" in terminal(output)["message"]
    assert not (tmp_path / "conversation.json").exists()


def test_snapshot_follows_native_session_rotation(tmp_path, monkeypatch):
    result = {"completed": True, "final_response": "done", "messages": [{"role": "assistant", "content": "done"}]}
    output, calls = invoke(tmp_path, monkeypatch, result, rotated_session="compressed-session")
    hermes_runner.main()
    state = json.loads((tmp_path / "conversation.json").read_text(encoding="utf-8"))
    assert state["session_id"] == "compressed-session"
    assert calls[0]["session_db"].flushes == [result["messages"]]


@pytest.mark.parametrize("end_reason", ["agent_close", "compression", "session_reset", None])
def test_resume_only_reopens_process_closed_session(tmp_path, monkeypatch, end_reason):
    existing = {"schema": 1, "session_id": "prior", "messages": [{"role": "user", "content": "hello"}]}
    result = {"completed": True, "final_response": "done", "messages": [*existing["messages"],
                                                                            {"role": "assistant", "content": "done"}]}
    output, calls = invoke(tmp_path, monkeypatch, result, existing=existing, end_reason=end_reason)
    hermes_runner.main()
    assert calls[0]["session_db"].reopened == (["prior"] if end_reason == "agent_close" else [])


def test_completed_children_resume_parent_before_request_result(tmp_path, monkeypatch):
    delivery = hermes_completion.Delivery({"type": "async_delegation", "delegation_id": "deleg-one"}, "claim", "CHILD_RESULTS")
    history = []
    def respond(**kwargs):
        text = "检查还在进行" if kwargs["user_message"] == "hello" else "已汇总两个子任务"
        history.extend([{"role": "user", "content": kwargs["user_message"]},
                        {"role": "assistant", "content": text}])
        return {"completed": True, "final_response": text, "messages": list(history)}
    output, calls = invoke(tmp_path, monkeypatch, respond, deliveries=[delivery])
    hermes_runner.main()
    assert [c["user_message"] for c in calls if isinstance(c, dict) and "user_message" in c] == ["hello", "CHILD_RESULTS"]
    assert [f["type"] for f in frames(output)] == ["ready", "assistant_message", "tool_start", "tool_end", "assistant_message", "input_barrier", "result"]
    assert terminal(output)["text"] == "已汇总两个子任务"
    committed = [f for f in frames(output) if f["type"] == "assistant_message"]
    assert [f["text"] for f in committed] == ["检查还在进行", "已汇总两个子任务"]
    assert terminal(output)["message_id"] == committed[-1]["id"]
    snapshot = json.loads((tmp_path / "conversation.json").read_text(encoding="utf-8"))
    assert snapshot["completion_receipts"] == ["deleg-one"]
    assert ("ack", "deleg-one") in calls


def test_native_interim_callback_commits_without_guessing_stream_whitespace(tmp_path, monkeypatch):
    def respond(**kwargs):
        callbacks = calls[0]
        callbacks["stream_delta_callback"]("one\n\ntwo")
        callbacks["stream_delta_callback"](None)
        assert not any(f["type"] == "assistant_message" for f in frames(output))
        callbacks["interim_assistant_callback"]("one\n\ntwo", already_streamed=True)
        assert frames(output)[-1]["type"] == "assistant_message"
        return {"completed": True, "final_response": "final", "messages": []}
    output, calls = invoke(tmp_path, monkeypatch, respond)
    hermes_runner.main()
    committed = [f for f in frames(output) if f["type"] == "assistant_message"]
    assert [f["text"] for f in committed] == ["one\n\ntwo", "final"]
    assert len({f["id"] for f in committed}) == 2


def test_failed_continuation_releases_claim_and_does_not_ack(tmp_path, monkeypatch):
    delivery = hermes_completion.Delivery({"type": "async_delegation", "delegation_id": "deleg-one"}, "claim", "CHILD_RESULTS")
    def respond(**kwargs):
        if kwargs["user_message"] == "CHILD_RESULTS":
            return {"completed": False, "error": "model unavailable"}
        return {"completed": True, "final_response": "waiting", "messages": []}
    output, calls = invoke(tmp_path, monkeypatch, respond, deliveries=[delivery])
    with pytest.raises(SystemExit):
        hermes_runner.main()
    assert ("release", "deleg-one") in calls
    assert ("ack", "deleg-one") not in calls
    assert json.loads((tmp_path / "conversation.json").read_text(encoding="utf-8"))["completion_receipts"] == []
    assert "model unavailable" in terminal(output)["message"]


def test_receipt_replay_acknowledges_without_running_parent_twice(tmp_path, monkeypatch):
    existing = {"schema": 2, "session_id": "prior", "messages": [], "completion_receipts": ["deleg-one"]}
    delivery = hermes_completion.Delivery({"type": "async_delegation", "delegation_id": "deleg-one"}, "claim", "ALREADY_CONSUMED")
    output, calls = invoke(tmp_path, monkeypatch, {"completed": True, "final_response": "done", "messages": []},
                           existing=existing, deliveries=[delivery])
    hermes_runner.main()
    assert len([c for c in calls if isinstance(c, dict) and "user_message" in c]) == 1
    assert ("ack", "deleg-one") in calls


def test_corrupt_delivery_receipts_are_rejected(tmp_path, monkeypatch):
    output, calls = invoke(tmp_path, monkeypatch, {},
        existing={"schema": 2, "session_id": "prior", "messages": [], "completion_receipts": "bad"})
    with pytest.raises(SystemExit):
        hermes_runner.main()
    assert not calls
    assert "completion receipts" in terminal(output)["message"]


@pytest.mark.parametrize("value,failed", [
    ('{"error":"permission denied"}', True), ({"error": "tool crashed"}, True),
    ('{"error":null,"output":"ok"}', False), ("plain tool output", False)])
def test_serialized_tool_errors_are_projected_as_failures(value, failed):
    assert hermes_runner.tool_failed(value) is failed
