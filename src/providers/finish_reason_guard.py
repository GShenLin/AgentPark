"""Safety and output-length finish_reason / stop_reason guard for LLM provider runtimes."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

SAFETY_FINISH_REASONS = frozenset({
    "content_filter",
    "refusal",
    "safety",
    "recitation",
    "prohibited_content",
    "spii",
    "blocklist",
})

LENGTH_FINISH_REASONS = frozenset({
    "length",
    "max_tokens",
    "max_output_tokens",
    "model_context_window_exceeded",
})

_SAFETY_FALLBACK_TEXT = (
    "The model stopped generating due to a safety or content-policy restriction. "
    "Any partial tool calls were suppressed."
)
_LENGTH_FALLBACK_TEXT = (
    "The model reached its maximum output token limit before completing the turn. "
    "Truncated tool calls were suppressed to protect workspace files; ask to continue if needed."
)


@dataclass(frozen=True)
class FinishReasonDecision:
    suppress_tools: bool
    stop_reason: str = ""
    fallback_text: str = ""
    raw_reason: str = ""


def extract_choice_finish_reason(result: object, selected_idx: int | None = 0) -> str:
    """Extract normalized finish_reason / stop_reason from OpenAI-like or Claude-like response payloads."""
    if not isinstance(result, dict):
        return ""
    choices = result.get("choices")
    if isinstance(choices, list) and choices:
        idx = selected_idx if isinstance(selected_idx, int) and 0 <= selected_idx < len(choices) else 0
        choice = choices[idx]
        if isinstance(choice, dict):
            reason = str(choice.get("finish_reason") or choice.get("stop_reason") or "").strip()
            if reason:
                return reason
    top_reason = str(result.get("stop_reason") or result.get("finish_reason") or "").strip()
    if top_reason:
        return top_reason
    incomplete = result.get("incomplete_details")
    if isinstance(incomplete, dict):
        return str(incomplete.get("reason") or "").strip()
    return ""


def evaluate_finish_reason(
    raw_reason: object,
    *,
    has_tool_calls: bool,
    content_text: str = "",
) -> FinishReasonDecision:
    """Block truncated or safety-refused tool calls and backfill empty assistant text."""
    normalized = str(raw_reason or "").strip().lower()
    if not normalized:
        return FinishReasonDecision(suppress_tools=False)

    has_text = bool(str(content_text or "").strip())
    if normalized in SAFETY_FINISH_REASONS:
        return FinishReasonDecision(
            suppress_tools=True,
            stop_reason="safety_capped",
            fallback_text="" if has_text else _SAFETY_FALLBACK_TEXT,
            raw_reason=normalized,
        )
    if normalized in LENGTH_FINISH_REASONS:
        if has_tool_calls or not has_text:
            return FinishReasonDecision(
                suppress_tools=True,
                stop_reason="model_length_capped",
                fallback_text="" if has_text else _LENGTH_FALLBACK_TEXT,
                raw_reason=normalized,
            )
    return FinishReasonDecision(suppress_tools=False, raw_reason=normalized)


__all__ = [
    "FinishReasonDecision",
    "LENGTH_FINISH_REASONS",
    "SAFETY_FINISH_REASONS",
    "evaluate_finish_reason",
    "extract_choice_finish_reason",
]
