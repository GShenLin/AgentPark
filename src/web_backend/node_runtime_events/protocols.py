"""Callback protocols and constants for node runtime event sinking."""
from __future__ import annotations

from typing import Callable, Protocol

LogGraphEvent = Callable[..., None]
AppendRuntimeLog = Callable[..., None]
AppendToolCallEntry = Callable[[str, str, dict], None]
RuntimeEventEmit = Callable[..., dict]
NODE_RUNTIME_EVENTS_FILENAME = "runtime_events.jsonl"


class UpdateLiveOutput(Protocol):
    def __call__(
        self,
        graph_id: str,
        node_id: str,
        text: str,
        *,
        trace_id: str = "",
        delta: str = "",
    ) -> None:
        ...


class UpdateLiveThinking(Protocol):
    def __call__(
        self,
        graph_id: str,
        node_id: str,
        text: str,
        *,
        trace_id: str = "",
        event: dict | None = None,
        delta: str = "",
    ) -> None:
        ...


class UpdateLiveActivity(Protocol):
    def __call__(
        self,
        graph_id: str,
        node_id: str,
        block: dict,
        *,
        trace_id: str = "",
        event: dict | None = None,
    ) -> None:
        ...


class RemoveLiveActivity(Protocol):
    def __call__(
        self,
        graph_id: str,
        node_id: str,
        block_id: str,
        *,
        trace_id: str = "",
        event: dict | None = None,
    ) -> None:
        ...


class PublishLiveEvent(Protocol):
    def __call__(
        self,
        graph_id: str,
        node_id: str,
        event_type: str,
        event: dict | None = None,
        *,
        trace_id: str = "",
    ) -> None:
        ...


class PublishCompletionEvent(PublishLiveEvent, Protocol):
    pass
