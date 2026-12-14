"""Concurrent native redirect admission and an explicit request-completion fence.

Executed by Hermes's Python. Only the conversation thread calls run_conversation;
the input thread uses the SDK's thread-safe redirect surface. Text rejected at a
native turn boundary is retained for the next native turn in the same request.
"""
from __future__ import annotations

import json
import queue
import threading


class HermesInput:
    def __init__(self, stream, agent, emit):
        self.stream, self.agent, self.emit = stream, agent, emit
        self.lock = threading.RLock()
        self.condition = threading.Condition(self.lock)
        self.turns = queue.Queue()
        self.pending: list[str] = []
        self.active = False
        self.fencing = False
        self.settled = False
        self.eof = False
        self.error: BaseException | None = None
        self.reader = threading.Thread(target=self._read, daemon=True, name="hermes-live-input")
        self.reader.start()

    def _read(self):
        try:
            for line in self.stream:
                frame = json.loads(line)
                if not isinstance(frame, dict):
                    raise ValueError("Hermes input frame must be an object.")
                kind = frame.get("type")
                with self.condition:
                    if kind in {"turn", "redirect"}:
                        text = frame.get("text")
                        if not isinstance(text, str) or not text.strip():
                            raise ValueError("Hermes input requires non-empty string text.")
                        if kind == "turn":
                            self.turns.put(text)
                        elif self.settled:
                            raise ValueError("Hermes redirect arrived after the input fence.")
                        elif not self.active:
                            self.pending.append(text)
                        else:
                            accepted = self.agent.redirect(text)
                            if not isinstance(accepted, bool):
                                raise TypeError("Hermes redirect must return a boolean.")
                            if not accepted:
                                self.pending.append(text)
                    elif kind == "input_settled" and self.fencing and not self.settled:
                        self.settled = True
                    else:
                        raise ValueError(f"Unexpected Hermes input frame: {kind}")
                    self.condition.notify_all()
        except BaseException as exc:
            with self.condition:
                self.error = exc
            self.emit({"type": "error", "message": f"{type(exc).__name__}: {exc}"})
        finally:
            with self.condition:
                self.eof = True
                self.turns.put(None)
                self.condition.notify_all()

    def check(self):
        if self.error is not None:
            raise self.error

    def next_turn(self):
        text = self.turns.get()
        self.check()
        return text

    def run(self, **kwargs):
        with self.lock:
            self.check()
            self.active = True
        try:
            result = self.agent.run_conversation(**kwargs)
        finally:
            with self.lock:
                self.active = False
        with self.lock:
            self.check()
            if not isinstance(result, dict):
                raise ValueError("Hermes run_conversation must return a result object.")
            # Native finalization returns guidance that arrived after its last
            # model call. A second drain closes the finalizer/return race.
            for text in (result.get("pending_steer"), self.agent._drain_pending_steer()):
                if text is not None:
                    if not isinstance(text, str) or not text.strip():
                        raise ValueError("Hermes pending steer requires non-empty text.")
                    self.pending.append(text)
            return result

    def has_pending(self):
        with self.lock:
            self.check()
            return bool(self.pending)

    def take_pending(self):
        with self.lock:
            self.check()
            text = "\n\n".join(self.pending)
            self.pending.clear()
            return text or None

    def finish(self):
        with self.condition:
            self.fencing, self.settled = True, False
            self.emit({"type": "input_barrier"})
            self.condition.wait_for(lambda: self.settled or self.eof)
            self.check()
            if not self.settled:
                raise RuntimeError("Hermes input closed before the completion fence.")
            self.fencing = False
            text = self.take_pending()
            if text is not None:
                self.settled = False
                self.emit({"type": "input_resumed"})
            return text

    def completed(self):
        with self.lock:
            self.settled = False
