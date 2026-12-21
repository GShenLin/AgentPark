"""A session-local copy of accepted human text for the active visual learner."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from threading import Lock
from time import perf_counter

from .message_protocol import TextPart, normalize_message_envelope
from .tool_contracts import current_tool_task


@dataclass(frozen=True)
class Teaching:
    number: int
    received: float
    text: str


_lock = Lock()
_sessions = {}


class TeachingInbox:
    def __init__(self):
        self._messages = {}
        self._key = None
        self._task = None

    def bind(self, context):
        if not context.node_directory or not context.graph_id or context.subagent_depth:
            return
        self._task = current_tool_task()
        self._key = (context.graph_id, Path(context.node_directory).resolve())
        with _lock:
            _sessions[self._key] = self

    def close(self):
        with _lock:
            if _sessions.get(self._key) is self:
                del _sessions[self._key]
            self._task = None

    def since(self, cursor):
        with _lock:
            return tuple(n for n in self._messages.values() if n.number > cursor)


def notify_immediate_message(graph, directory):
    """Wake the owning chat wait only after its queue has accepted immediate delivery."""
    with _lock:
        inbox = _sessions.get((graph, Path(directory).resolve()))
        task = inbox._task if inbox is not None else None
    if task is not None:
        task.notify_waiter("immediate_message")


def offer_teaching(graph, directory, trace, envelope):
    key = (graph, Path(directory).resolve())
    with _lock:
        inbox = _sessions.get(key)
    if inbox is None:
        return False
    message = normalize_message_envelope(envelope)
    if message.role != 'user':
        return False
    text = '\n'.join(p.text for p in message.parts if isinstance(p, TextPart)).strip()
    if not text:
        return False
    with _lock:
        if _sessions.get(key) is not inbox or trace in inbox._messages:
            return False
        inbox._messages[trace] = Teaching(len(inbox._messages)+1, perf_counter(), text)
        return True
