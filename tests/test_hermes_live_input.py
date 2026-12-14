"""Native redirect admission, boundary delivery, and host protocol integration."""
import json
import queue
import threading
from types import SimpleNamespace

import pytest

from src.harness.adapters.hermes_input import HermesInput
from src.harness.adapters.hermes_agent import Adapter
from src.harness.events import HarnessEvents


class Input:
    def __init__(self):
        self.lines = queue.Queue()

    def send(self, frame):
        self.lines.put(json.dumps(frame) + "\n")

    def __iter__(self):
        while line := self.lines.get():
            yield line

    def close(self):
        self.lines.put("")


def test_redirect_reaches_running_sdk_without_waiting_for_turn_end():
    stream, entered, redirected = Input(), threading.Event(), threading.Event()
    thread_ids = []

    class Agent:
        def run_conversation(self, **kwargs):
            thread_ids.append(threading.get_ident())
            entered.set()
            assert redirected.wait(3), "Input did not arrive during inference"
            return {"completed": True}

        def redirect(self, text):
            assert text == "new constraint"
            thread_ids.append(threading.get_ident())
            redirected.set()
            return True

        def _drain_pending_steer(self):
            return None

    inputs = HermesInput(stream, Agent(), lambda frame: None)
    sender = threading.Thread(target=lambda: (entered.wait(3), stream.send({"type": "redirect", "text": "new constraint"})))
    sender.start()
    try:
        assert inputs.run(user_message="original")["completed"]
        assert thread_ids[0] != thread_ids[1]
        assert inputs.take_pending() is None
    finally:
        stream.close()
        sender.join(3)
        inputs.reader.join(3)


def test_completion_fence_keeps_late_input_in_same_request():
    stream, frames = Input(), []
    def emit(frame):
        frames.append(frame)
        if frame["type"] == "input_barrier":
            stream.send({"type": "redirect", "text": "arrived just before completion"})
            stream.send({"type": "input_settled"})
    inputs = HermesInput(stream, SimpleNamespace(), emit)
    try:
        assert inputs.finish() == "arrived just before completion"
        assert [frame["type"] for frame in frames] == ["input_barrier", "input_resumed"]
    finally:
        stream.close()
        inputs.reader.join(3)


def test_native_pending_steer_and_finalizer_race_are_both_preserved():
    stream = Input()
    agent = SimpleNamespace(run_conversation=lambda **kwargs: {"pending_steer": "late native input"},
                            _drain_pending_steer=lambda: "after finalizer")
    inputs = HermesInput(stream, agent, lambda frame: None)
    try:
        inputs.run()
        assert inputs.take_pending() == "late native input\n\nafter finalizer"
    finally:
        stream.close()
        inputs.reader.join(3)


def test_native_boundary_rejection_is_retained_and_errors_are_visible():
    stream, rejected = Input(), threading.Event()
    def redirect(text):
        rejected.set()
        return False
    inputs = HermesInput(stream, SimpleNamespace(redirect=redirect), lambda frame: None)
    try:
        inputs.active = True
        stream.send({"type": "redirect", "text": "between tool batches"})
        assert rejected.wait(3)
        assert inputs.take_pending() == "between tool batches"
        stream.send({"type": "unknown"})
        inputs.reader.join(3)
        with pytest.raises(ValueError, match="Unexpected Hermes input"):
            inputs.check()
    finally:
        stream.close()
        inputs.reader.join(3)


def test_host_forwards_input_during_silence_and_stops_after_fence():
    batches = iter([["during inference"], ["last input"], ["must stay pending"]])
    frames = iter([{"type": "input_barrier"}, {"type": "assistant_message", "id": "a1", "text": "done"},
                   {"type": "result", "text": "done", "message_id": "a1"}])
    sent = []
    class Client:
        def send(self, frame):
            sent.append(frame)
        def receive(self, *, on_poll):
            on_poll()
            return next(frames)
    adapter = Adapter()
    adapter.client = Client()
    result = adapter.turn("first", SimpleNamespace(consume_user_inputs=lambda: next(batches)),
                          HarnessEvents("hermes_agent", "p", None))
    assert result.text == "done"
    assert sent == [{"type": "turn", "text": "first"},
                    {"type": "redirect", "text": "during inference"},
                    {"type": "redirect", "text": "last input"},
                    {"type": "input_settled"}]
    assert next(batches) == ["must stay pending"]


def test_shared_queue_preserves_routed_and_nondeveloper_work(tmp_path):
    from src.node_storage.state_store import _consume_node_mid_turn_user_inputs, _read_json_dict, _write_json_dict
    direct = {"source": "emit", "depth": 0, "_access_role": "developer",
              "payload": {"role": "user", "parts": [{"type": "text", "text": "correction"}]}}
    denied = {**direct, "_access_role": "nondeveloper"}
    routed = {**direct, "source": "propagate", "depth": 1}
    scheduled = {**direct, "source": "cron"}
    malformed = {**direct, "depth": "invalid"}
    path = str(tmp_path / "config.json")
    _write_json_dict(path, {"state": "working", "inflight": {"trace_id": "original"},
                            "pending": [direct, denied, routed, scheduled, malformed]})
    assert _consume_node_mid_turn_user_inputs(path, developer_only=True) == [direct]
    assert _read_json_dict(path)["pending"] == [denied, routed, scheduled, malformed]


def test_host_resumes_polling_when_late_input_extends_request():
    submitted, sent = [], []
    frames = iter([{"type": "input_barrier"}, {"type": "input_resumed"},
                   {"type": "input_barrier"}, {"type": "assistant_message", "id": "a1", "text": "corrected"},
                   {"type": "result", "text": "corrected", "message_id": "a1"}])
    def consume():
        submitted.append(True)
        return []
    class Client:
        def send(self, frame):
            sent.append(frame)
        def receive(self, *, on_poll):
            on_poll()
            return next(frames)
    adapter = Adapter()
    adapter.client = Client()
    assert adapter.turn("first", SimpleNamespace(consume_user_inputs=consume),
                        HarnessEvents("hermes_agent", "p", None)).text == "corrected"
    assert len(submitted) == 4
    assert [frame["type"] for frame in sent] == ["turn", "input_settled", "input_settled"]
