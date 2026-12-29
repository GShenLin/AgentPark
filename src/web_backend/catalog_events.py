"""Thread-safe real-time change event bus for model, skill, and plugin catalogs."""
from __future__ import annotations

from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
import threading
import time
from typing import Any, Literal

CatalogTopic = Literal["model_list", "skills", "plugins"]
CATALOG_TOPICS: tuple[CatalogTopic, ...] = ("model_list", "skills", "plugins")


@dataclass(frozen=True)
class CatalogChangeEvent:
    """Structured event emitted whenever a catalog topic advances revision."""

    topic: CatalogTopic
    revision: int
    provider_id: str | None
    reason: str
    payload: dict[str, Any]
    timestamp: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "event": "catalog_changed",
            "topic": self.topic,
            "revision": self.revision,
            "provider_id": self.provider_id,
            "reason": self.reason,
            "payload": dict(self.payload),
            "timestamp": self.timestamp,
        }


class CatalogEventBus:
    """Monotonic-revision event bus with stale-refresh protection and deduplication."""

    def __init__(self, *, history_limit: int = 128) -> None:
        self._lock = threading.Lock()
        self._revisions: dict[CatalogTopic, int] = {topic: 0 for topic in CATALOG_TOPICS}
        self._subscribers: list[Callable[[CatalogChangeEvent], None]] = []
        self._history_limit = max(1, int(history_limit))
        self._history: dict[CatalogTopic, deque[CatalogChangeEvent]] = {
            topic: deque(maxlen=self._history_limit) for topic in CATALOG_TOPICS
        }
        self._recent_dedupe: dict[tuple[CatalogTopic, str], float] = {}

    @staticmethod
    def _validate_topic(topic: str) -> CatalogTopic:
        if topic not in CATALOG_TOPICS:
            raise ValueError(f"unsupported catalog event topic: {topic!r}")
        return topic  # type: ignore[return-value]

    def subscribe(self, callback: Callable[[CatalogChangeEvent], None]) -> Callable[[], None]:
        if not callable(callback):
            raise TypeError("catalog event subscriber must be callable")
        with self._lock:
            if callback not in self._subscribers:
                self._subscribers.append(callback)

        def unsubscribe() -> None:
            with self._lock:
                try:
                    self._subscribers.remove(callback)
                except ValueError:
                    pass

        return unsubscribe

    def attach_graph_event_stream(self, graph_events: Any, *, graph_id: str = "default") -> Callable[[], None]:
        """Forward catalog change events into WebBackend's GraphEventStreamStore."""
        return self.subscribe(lambda event: graph_events.publish(graph_id, event.to_dict()))

    def get_revisions(self) -> dict[CatalogTopic, int]:
        with self._lock:
            return dict(self._revisions)

    def get_revision(self, topic: CatalogTopic) -> int:
        valid = self._validate_topic(topic)
        with self._lock:
            return self._revisions[valid]

    def get_recent_events(
        self,
        topic: CatalogTopic | None = None,
        *,
        since_revision: int = 0,
    ) -> list[dict[str, Any]]:
        with self._lock:
            if topic is not None:
                valid = self._validate_topic(topic)
                items = [e.to_dict() for e in self._history[valid] if e.revision > since_revision]
                return items
            combined = [
                e.to_dict()
                for key in CATALOG_TOPICS
                for e in self._history[key]
                if e.revision > since_revision
            ]
        combined.sort(key=lambda item: (item["timestamp"], item["topic"], item["revision"]))
        return combined

    def publish(
        self,
        topic: CatalogTopic,
        *,
        provider_id: str | None = None,
        reason: str = "",
        payload: Mapping[str, Any] | None = None,
        expected_min_revision: int | None = None,
        dedupe_key: str | None = None,
        dedupe_window_seconds: float = 0.0,
    ) -> CatalogChangeEvent | None:
        """Advance topic revision and notify subscribers, rejecting stale or duplicate publishes."""
        valid_topic = self._validate_topic(topic)
        if expected_min_revision is not None and (
            isinstance(expected_min_revision, bool) or not isinstance(expected_min_revision, int) or expected_min_revision < 0
        ):
            raise ValueError("expected_min_revision must be a non-negative integer")
        if dedupe_window_seconds < 0:
            raise ValueError("dedupe_window_seconds must be non-negative")

        cleaned_provider = provider_id.strip() if isinstance(provider_id, str) and provider_id.strip() else None
        cleaned_reason = str(reason or "").strip()
        event_payload = dict(payload) if payload is not None else {}
        now_monotonic = time.monotonic()

        with self._lock:
            current = self._revisions[valid_topic]
            if expected_min_revision is not None and expected_min_revision < current:
                return None

            if dedupe_key and dedupe_window_seconds > 0.0:
                key = (valid_topic, dedupe_key)
                last_seen = self._recent_dedupe.get(key)
                if last_seen is not None and (now_monotonic - last_seen) < dedupe_window_seconds:
                    return None
                self._recent_dedupe[key] = now_monotonic
                if len(self._recent_dedupe) > 256:
                    cutoff = now_monotonic - max(dedupe_window_seconds, 60.0)
                    self._recent_dedupe = {k: ts for k, ts in self._recent_dedupe.items() if ts >= cutoff}

            next_revision = current + 1
            self._revisions[valid_topic] = next_revision
            event = CatalogChangeEvent(
                topic=valid_topic,
                revision=next_revision,
                provider_id=cleaned_provider,
                reason=cleaned_reason,
                payload=event_payload,
                timestamp=datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            )
            self._history[valid_topic].append(event)
            subscribers = tuple(self._subscribers)

        first_error: Exception | None = None
        for subscriber in subscribers:
            try:
                subscriber(event)
            except Exception as exc:
                if first_error is None:
                    first_error = exc
        if first_error is not None:
            raise first_error
        return event

    def reset(self) -> None:
        with self._lock:
            self._revisions = {topic: 0 for topic in CATALOG_TOPICS}
            self._subscribers.clear()
            self._history = {topic: deque(maxlen=self._history_limit) for topic in CATALOG_TOPICS}
            self._recent_dedupe.clear()


_DEFAULT_BUS = CatalogEventBus()


def get_catalog_event_bus() -> CatalogEventBus:
    return _DEFAULT_BUS


def get_catalog_revisions(*, bus: CatalogEventBus | None = None) -> dict[CatalogTopic, int]:
    return (bus or _DEFAULT_BUS).get_revisions()


def subscribe_catalog_events(
    callback: Callable[[CatalogChangeEvent], None],
    *,
    bus: CatalogEventBus | None = None,
) -> Callable[[], None]:
    return (bus or _DEFAULT_BUS).subscribe(callback)


def publish_model_list_changed(
    provider_id: str | None = None,
    *,
    reason: str = "model_list_updated",
    payload: Mapping[str, Any] | None = None,
    expected_min_revision: int | None = None,
    dedupe_key: str | None = None,
    dedupe_window_seconds: float = 0.0,
    bus: CatalogEventBus | None = None,
) -> CatalogChangeEvent | None:
    return (bus or _DEFAULT_BUS).publish(
        "model_list",
        provider_id=provider_id,
        reason=reason,
        payload=payload,
        expected_min_revision=expected_min_revision,
        dedupe_key=dedupe_key,
        dedupe_window_seconds=dedupe_window_seconds,
    )


def publish_skills_changed(
    provider_id: str | None = None,
    *,
    reason: str = "skills_updated",
    payload: Mapping[str, Any] | None = None,
    expected_min_revision: int | None = None,
    dedupe_key: str | None = None,
    dedupe_window_seconds: float = 0.0,
    bus: CatalogEventBus | None = None,
) -> CatalogChangeEvent | None:
    return (bus or _DEFAULT_BUS).publish(
        "skills",
        provider_id=provider_id,
        reason=reason,
        payload=payload,
        expected_min_revision=expected_min_revision,
        dedupe_key=dedupe_key,
        dedupe_window_seconds=dedupe_window_seconds,
    )


def publish_plugins_changed(
    provider_id: str | None = None,
    *,
    reason: str = "plugins_updated",
    payload: Mapping[str, Any] | None = None,
    expected_min_revision: int | None = None,
    dedupe_key: str | None = None,
    dedupe_window_seconds: float = 0.0,
    bus: CatalogEventBus | None = None,
) -> CatalogChangeEvent | None:
    return (bus or _DEFAULT_BUS).publish(
        "plugins",
        provider_id=provider_id,
        reason=reason,
        payload=payload,
        expected_min_revision=expected_min_revision,
        dedupe_key=dedupe_key,
        dedupe_window_seconds=dedupe_window_seconds,
    )


__all__ = [
    "CATALOG_TOPICS",
    "CatalogChangeEvent",
    "CatalogEventBus",
    "CatalogTopic",
    "get_catalog_event_bus",
    "get_catalog_revisions",
    "publish_model_list_changed",
    "publish_plugins_changed",
    "publish_skills_changed",
    "subscribe_catalog_events",
]
