"""Consume the session-scoped reply after a native sessions_yield turn."""
from __future__ import annotations


class OpenClawContinuation:
    def __init__(self, session_key: str, initial_run: str, on_event):
        self.session_key = session_key
        self.initial_run = initial_run
        self.on_event = on_event
        self.runs = {initial_run}
        self.result: dict | None = None

    def agent(self, payload: dict) -> None:
        key = payload.get("sessionKey")
        if key and key != self.session_key:
            return
        if not key and payload.get("runId") not in self.runs:
            return
        if payload.get("runId") != self.initial_run and payload.get("stream") == "assistant":
            return  # The scoped chat stream owns continuation text.
        if self.on_event:
            self.on_event(payload)

    def chat(self, payload: dict) -> None:
        if payload.get("sessionKey") != self.session_key:
            return
        run_id = payload.get("runId")
        if not isinstance(run_id, str) or not run_id:
            raise ValueError("OpenClaw chat event requires a runId.")
        self.runs.add(run_id)
        if run_id == self.initial_run:
            return
        state = payload.get("state")
        if state not in {"delta", "final", "error", "aborted"}:
            raise ValueError(f"Unsupported OpenClaw chat state: {state}")
        if state in {"error", "aborted"}:
            raise RuntimeError(f"OpenClaw continuation {state}: {payload.get('errorMessage') or payload.get('stopReason')}")
        if state == "delta" and self.on_event:
            delta = payload.get("deltaText")
            if not isinstance(delta, str):
                raise ValueError("OpenClaw chat delta requires deltaText.")
            self.on_event({"runId": run_id + ":chat", "seq": payload["seq"],
                           "stream": "assistant", "data": {"delta": delta}})
        elif state == "final" and payload.get("yielded") is not True:
            message = payload.get("message")
            content = message.get("content") if isinstance(message, dict) else None
            if not isinstance(content, list) or message.get("role") != "assistant":
                raise ValueError("OpenClaw continuation requires an assistant message.")
            texts = [block["text"] for block in content if block.get("type") == "text"]
            if not texts or not all(isinstance(text, str) for text in texts):
                raise ValueError("OpenClaw continuation requires text output.")
            self.result = {"payloads": [{"text": "".join(texts)}]}
