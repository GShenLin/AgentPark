"""Reasoning and refusal segment tracking for OpenAI Responses streams."""
from __future__ import annotations

from typing import Any, Callable

from src.providers.openai_responses_tool_stream import int_or_none
from src.providers.responses_stream_diagnostics import build_reasoning_snapshot_diagnostics
from src.providers.responses_stream_events import (
    ResponsesReasoningDelta,
    ResponsesRefusalDelta,
    ResponsesStreamEvent,
    ResponsesStreamFailure,
)


def extract_reasoning_text(event: dict[str, Any]) -> str:
    for key in ("delta", "text", "summary_text", "reasoning_text", "reasoning_content"):
        value = event.get(key)
        if isinstance(value, str) and value:
            return value
    part = event.get("part")
    if isinstance(part, dict):
        return extract_reasoning_text(part)
    summary = event.get("summary")
    if isinstance(summary, list):
        parts = [item["text"] for item in summary if isinstance(item, dict) and isinstance(item.get("text"), str)]
        if parts:
            return "".join(parts)
    item = event.get("item")
    if isinstance(item, dict):
        return extract_reasoning_text(item)
    return ""


def reasoning_segment_index(event: dict[str, Any]) -> int:
    for key in ("summary_index", "content_index"):
        value = int_or_none(event.get(key))
        if value is not None:
            return value
    return 0


class ReasoningAndRefusalAccumulator:
    """Maintains streamed text snapshots per segment for reasoning and refusals."""

    def __init__(self, *, provider: str, failure_factory: Callable[..., ResponsesStreamFailure]) -> None:
        self.provider = provider
        self._failure = failure_factory
        self._reasoning_text_by_segment: dict[tuple[str, int], str] = {}
        self._refusal_text_by_segment: dict[tuple[str, int], str] = {}

    def refusal_events(self, event: dict[str, Any], raw_type: str, event_type: str) -> list[ResponsesStreamEvent]:
        item_id = str(event.get("item_id") or "").strip()
        output_index = int_or_none(event.get("output_index"))
        content_index = int_or_none(event.get("content_index"))
        segment_key = (item_id or f"output:{output_index}", content_index if content_index is not None else 0)
        previous = self._refusal_text_by_segment.get(segment_key, "")

        if event_type.endswith(".delta"):
            delta = event.get("delta")
            if not isinstance(delta, str):
                return [
                    self._failure(
                        message="Responses refusal.delta event requires string delta",
                        code="invalid_refusal_delta",
                        event_type=raw_type,
                    )
                ]
            text = previous + delta
            status = "in_progress"
        else:
            snapshot = event.get("refusal")
            if not isinstance(snapshot, str):
                return [
                    self._failure(
                        message="Responses refusal.done event requires string refusal",
                        code="invalid_refusal_snapshot",
                        event_type=raw_type,
                    )
                ]
            if not snapshot.startswith(previous):
                return [
                    self._failure(
                        message=(
                            "Responses refusal completion snapshot does not extend the streamed text "
                            f"for item {item_id or '<unknown>'}, content {content_index if content_index is not None else 0}"
                        ),
                        code="inconsistent_refusal_snapshot",
                        event_type=raw_type,
                        details={
                            "item_id": item_id,
                            "output_index": output_index,
                            "content_index": content_index,
                            "streamed_length": len(previous),
                            "snapshot_length": len(snapshot),
                        },
                    )
                ]
            delta = snapshot[len(previous) :]
            text = snapshot
            status = "completed"

        self._refusal_text_by_segment[segment_key] = text
        if not delta and status != "completed":
            return []
        return [
            ResponsesRefusalDelta(
                delta=delta,
                text=text,
                item_id=item_id,
                output_index=output_index,
                content_index=content_index,
                provider=self.provider,
                status=status,
            )
        ]

    def reasoning_events(self, event: dict[str, Any], raw_type: str, event_type: str) -> list[ResponsesStreamEvent]:
        item_id = str(event.get("item_id") or "").strip()
        output_index = int_or_none(event.get("output_index"))
        segment_index = reasoning_segment_index(event)
        segment_key = (item_id or f"output:{output_index}", segment_index)

        if event_type.endswith("reasoning_summary_part.added"):
            self._reasoning_text_by_segment[segment_key] = ""
            return []

        text = extract_reasoning_text(event)
        if not text:
            return []
        previous = self._reasoning_text_by_segment.get(segment_key, "")

        if event_type.endswith(".delta"):
            delta = text
            self._reasoning_text_by_segment[segment_key] = previous + delta
        elif event_type.endswith(".done"):
            if text == previous:
                return []
            if not text.startswith(previous):
                return [
                    self._failure(
                        message=(
                            "Responses reasoning completion snapshot does not extend the streamed text "
                            f"for item {item_id or '<unknown>'}, segment {segment_index}"
                        ),
                        code="inconsistent_reasoning_snapshot",
                        event_type=raw_type,
                        details=build_reasoning_snapshot_diagnostics(
                            event=event,
                            item_id=item_id,
                            output_index=output_index,
                            segment_index=segment_index,
                            streamed_text=previous,
                            snapshot_text=text,
                        ),
                    )
                ]
            delta = text[len(previous) :]
            self._reasoning_text_by_segment[segment_key] = text
        else:
            return []

        if not delta:
            return []
        return [
            ResponsesReasoningDelta(
                delta=delta,
                item_id=item_id,
                output_index=output_index,
                content_index=int_or_none(event.get("content_index")),
                provider=self.provider,
                raw_event_type=raw_type,
            )
        ]

    def reasoning_item_done_events(
        self,
        event: dict[str, Any],
        raw_type: str,
        item: dict[str, Any],
    ) -> list[ResponsesStreamEvent]:
        summary = item.get("summary")
        if not isinstance(summary, list):
            return []
        events: list[ResponsesStreamEvent] = []
        for summary_index, part in enumerate(summary):
            if not isinstance(part, dict):
                continue
            part_event = {
                "type": raw_type,
                "item_id": str(item.get("id") or event.get("item_id") or "").strip(),
                "output_index": event.get("output_index"),
                "summary_index": summary_index,
                "part": part,
            }
            events.extend(self.reasoning_events(part_event, raw_type, raw_type.lower()))
        return events
