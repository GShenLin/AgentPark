"""Track Gateway chat.send steering receipts alongside the active agent RPC."""
import uuid

from .user_inputs import take_user_inputs


class OpenClawInputs:
    def __init__(self, gateway, ws, session_key, consume, on_event):
        self.gateway, self.ws, self.session_key = gateway, ws, session_key
        self.consume, self.on_event = consume, on_event
        self.requests: dict[str, str] = {}
        self.runs: set[str] = set()
        self.finished: set[str] = set()
        self.result = None
        self.needs_continuation = False

    @property
    def busy(self):
        return bool(self.requests or self.runs - self.finished)

    def poll(self):
        for text in take_user_inputs(self.consume):
            run_id = uuid.uuid4().hex
            ident = self.gateway._send(self.ws, "chat.send", {"sessionKey": self.session_key,
                "message": text, "queueMode": "steer", "deliver": False, "idempotencyKey": run_id})
            self.requests[ident] = run_id
            self.runs.add(run_id)

    def response(self, frame):
        ident = frame.get("id")
        if ident not in self.requests:
            return False
        run_id = self.requests.pop(ident)
        payload = frame.get("payload")
        if frame.get("ok") is not True:
            raise RuntimeError(f"OpenClaw live input rejected: {frame.get('error')}")
        if (not isinstance(payload, dict) or payload.get("runId") != run_id
                or payload.get("status") not in {"started", "in_flight", "ok", "accepted"}):
            raise ValueError(f"Invalid OpenClaw live input receipt: {frame}")
        return True

    def chat(self, payload):
        if payload.get("sessionKey") != self.session_key or payload.get("runId") not in self.runs:
            return False
        run_id, state = payload["runId"], payload.get("state")
        if state not in {"delta", "final", "error", "aborted"}:
            raise ValueError(f"Unsupported OpenClaw live input state: {state}")
        if state in {"error", "aborted"}:
            raise RuntimeError(f"OpenClaw live input {state}: {payload.get('errorMessage')}")
        if state == "delta" and self.on_event:
            text = payload.get("deltaText")
            if not isinstance(text, str):
                raise ValueError("OpenClaw live input delta requires text.")
            self.on_event({"runId": run_id + ":chat", "seq": payload["seq"],
                           "stream": "assistant", "data": {"delta": text}})
        elif state == "final":
            self.finished.add(run_id)
            if payload.get("yielded") is True:
                self.needs_continuation = True
                return True
            # A steer receipt may finish without its own assistant message: the
            # original agent RPC owns that reply. A new turn owns its chat final.
            message = payload.get("message")
            if message is not None:
                if not isinstance(message, dict) or message.get("role") != "assistant" or not isinstance(message.get("content"), list):
                    raise ValueError("OpenClaw live input final requires an assistant message.")
                texts = [block["text"] for block in message["content"] if block.get("type") == "text"]
                if not all(isinstance(text, str) for text in texts):
                    raise ValueError("OpenClaw live input final requires text blocks.")
                if texts:
                    self.result = {"payloads": [{"text": "".join(texts)}]}
        return True
