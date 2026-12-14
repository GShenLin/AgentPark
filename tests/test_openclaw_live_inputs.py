"""Gateway response multiplexing and final replies for active and late steering."""
import json
import threading
from collections import deque
from types import SimpleNamespace

import pytest

from src.harness.openclaw_gateway import OpenClawGateway
from src.runtime_cancellation import CancellationRequested


@pytest.mark.parametrize("mode", ["steer", "root_first", "followup_first", "yielded_followup"])
def test_gateway_tracks_live_input_receipt_and_final_after_root_boundary(mode):
    class Socket:
        def __init__(self):
            self.frames, self.sent = deque(), []
        def send(self, raw):
            frame = json.loads(raw)
            self.sent.append(frame)
            method, params = frame["method"], frame["params"]
            def response(payload):
                return {"type": "res", "id": frame["id"], "ok": True, "payload": payload}
            if method == "sessions.messages.subscribe":
                self.frames.append(response({}))
            elif method == "agent":
                self.root = frame["id"]
                self.frames.append(response({"status": "accepted", "runId": "root"}))
                if mode == "root_first":
                    self.root_result("old")
            elif method == "chat.send":
                assert params["queueMode"] == "steer"
                assert params["sessionKey"] == "session"
                self.frames.append(response({"status": "started", "runId": params["idempotencyKey"]}))
                payload = {"sessionKey": "session", "runId": params["idempotencyKey"], "state": "final"}
                if mode in {"root_first", "followup_first"}:
                    payload["message"] = {"role": "assistant", "content": [{"type": "text", "text": "corrected"}]}
                self.frames.append({"type": "event", "event": "chat", "payload": payload})
                if mode == "yielded_followup":
                    # This input yielded to native children, whose later parent
                    # continuation uses a different run identity.
                    payload["yielded"] = True
                    self.root_result("old")
                    self.frames.append({"type": "event", "event": "chat", "payload": {
                        "sessionKey": "session", "runId": "resume", "state": "final",
                        "message": {"role": "assistant", "content": [{"type": "text", "text": "corrected"}]}}})
                elif mode == "followup_first":
                    self.root_result("old")
                elif mode == "steer":
                    self.root_result("corrected")
            else:
                raise AssertionError("Unexpected request " + method)
        def root_result(self, text):
            self.frames.append({"type": "res", "id": self.root, "ok": True, "payload": {
                "status": "ok", "runId": "root", "result": {"payloads": [{"text": text}]}}})
        def recv(self, timeout):
            assert self.frames, "Gateway stopped before all receipts settled"
            return json.dumps(self.frames.popleft())
        def close(self):
            pass
    ws = Socket()
    client = OpenClawGateway.__new__(OpenClawGateway)
    client.process = SimpleNamespace(poll=lambda: None)
    client.methods = {"agent", "chat.send", "sessions.messages.subscribe"}
    client._connect = lambda *args: ws
    batches = iter([["new constraint"]])
    result = client.run({"sessionKey": "session", "idempotencyKey": "root", "message": "old"},
        cancel_source=None, on_event=None, consume_user_inputs=lambda: next(batches, []))
    assert result == {"payloads": [{"text": "corrected"}]}
    assert [f["method"] for f in ws.sent] == ["sessions.messages.subscribe", "agent", "chat.send"]
    assert not ws.frames


def test_cancellation_aborts_accepted_live_inputs_with_the_original_run():
    cancelled = threading.Event()
    class Socket:
        def __init__(self):
            self.frames, self.sent = deque(), []
        def send(self, raw):
            frame = json.loads(raw)
            self.sent.append(frame)
            base = {"type": "res", "id": frame["id"], "ok": True}
            if frame["method"] == "sessions.messages.subscribe":
                self.frames.append({**base, "payload": {}})
            elif frame["method"] == "agent":
                self.root = frame["id"]
                self.frames.append({**base, "payload": {"status": "accepted", "runId": "root"}})
            elif frame["method"] == "chat.send":
                self.frames.append({**base, "payload": {"status": "started", "runId": frame["params"]["idempotencyKey"]}})
                cancelled.set()
            elif frame["method"] == "chat.abort":
                assert frame["params"] == {"sessionKey": "session"}
                self.frames.extend([{"type": "res", "id": self.root, "ok": False, "error": {"code": "ABORTED"}},
                                    {**base, "payload": {"aborted": True}}])
        def recv(self, timeout):
            assert self.frames
            return json.dumps(self.frames.popleft())
        def close(self):
            pass
    ws = Socket()
    client = OpenClawGateway.__new__(OpenClawGateway)
    client.process = SimpleNamespace(poll=lambda: None)
    client.methods = {"agent", "chat.send", "sessions.messages.subscribe"}
    client._connect = lambda *args: ws
    batches = iter([["correction"]])
    with pytest.raises(CancellationRequested):
        client.run({"sessionKey": "session", "idempotencyKey": "root", "message": "old"},
            cancel_source=cancelled, on_event=None, consume_user_inputs=lambda: next(batches, []))
    assert ws.sent[-1]["method"] == "chat.abort"
    assert not ws.frames
