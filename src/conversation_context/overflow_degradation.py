"""5-level deterministic oldest-first transcript overflow degradation (0 LLM calls)."""
from __future__ import annotations

from dataclasses import dataclass
from enum import IntEnum
import json
from typing import Any

SHRINK_STEPS: tuple[float, ...] = (0.85, 0.70, 0.50, 0.35)
DEFAULT_CLIP_CHARS = 2000


class DegradationLevel(IntEnum):
    WHOLE = 0
    OUTPUTS_CLIPPED = 1
    OUTPUTS_REMOVED = 2
    USER_ONLY = 3
    OMITTED = 4


@dataclass(frozen=True)
class OverflowDegradationResult:
    messages: list[dict[str, Any]]
    estimated_tokens: int
    original_tokens: int
    target_tokens: int
    exchange_levels: tuple[int, ...]
    omitted_exchanges: int


def estimate_text_tokens(text: str) -> int:
    """CJK-aware token estimator (~1.5 CJK chars/tok, ~4 ASCII chars/tok)."""
    if not text:
        return 0
    cjk = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff" or "\u3040" <= ch <= "\u30ff" or "\uac00" <= ch <= "\ud7af")
    other = len(text) - cjk
    return max(1, int(cjk / 1.5 + other / 4.0 + 0.999))


def estimate_message_tokens(message: dict[str, Any]) -> int:
    content = message.get("content")
    total = 4  # message framing overhead
    if isinstance(content, str):
        total += estimate_text_tokens(content)
    elif isinstance(content, list):
        total += estimate_text_tokens(json.dumps(content, ensure_ascii=False))
    tool_calls = message.get("tool_calls")
    if isinstance(tool_calls, list) and tool_calls:
        total += estimate_text_tokens(json.dumps(tool_calls, ensure_ascii=False))
    parts = message.get("parts")
    if isinstance(parts, list) and parts:
        total += estimate_text_tokens(json.dumps(parts, ensure_ascii=False))
    return total


def _clip_head_tail(text: str, max_chars: int) -> str:
    if len(text) <= max_chars:
        return text
    omitted = len(text) - max_chars
    marker = f"\n... <{omitted} chars clipped> ...\n"
    if len(marker) >= max_chars:
        return text[:max_chars]
    avail = max_chars - len(marker)
    head = avail // 2
    tail = avail - head
    return text[:head] + marker + text[-tail:]


def _group_exchanges(messages: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[list[dict[str, Any]]]]:
    """Separate leading system/developer preamble from atomic user->assistant/tool exchanges."""
    preamble: list[dict[str, Any]] = []
    exchanges: list[list[dict[str, Any]]] = []
    for msg in messages:
        role = str(msg.get("role") or "").strip().lower()
        if not exchanges and role in {"system", "developer"}:
            preamble.append(msg)
            continue
        if role in {"user", "human"} or not exchanges:
            exchanges.append([msg])
        else:
            exchanges[-1].append(msg)
    return preamble, exchanges


def _render_exchange(exchange: list[dict[str, Any]], level: DegradationLevel, *, clip_chars: int) -> list[dict[str, Any]]:
    if level == DegradationLevel.WHOLE:
        return [dict(m) for m in exchange]
    if level == DegradationLevel.OMITTED:
        return []
    if level == DegradationLevel.USER_ONLY:
        kept: list[dict[str, Any]] = []
        for msg in exchange:
            role = str(msg.get("role") or "").strip().lower()
            if role in {"user", "human"}:
                content = msg.get("content")
                if isinstance(content, str) and len(content) > clip_chars:
                    kept.append({**msg, "content": _clip_head_tail(content, clip_chars)})
                else:
                    kept.append(dict(msg))
        # Preserve a compact final assistant text summary if one exists without tool calls.
        for msg in reversed(exchange):
            role = str(msg.get("role") or "").strip().lower()
            if role == "assistant" and not msg.get("tool_calls") and isinstance(msg.get("content"), str) and msg["content"].strip():
                kept.append({"role": "assistant", "content": _clip_head_tail(msg["content"], min(clip_chars // 2, 600))})
                break
        return kept

    rendered: list[dict[str, Any]] = []
    for msg in exchange:
        role = str(msg.get("role") or "").strip().lower()
        copy = dict(msg)
        if role in {"tool", "function"}:
            raw = copy.get("content")
            raw_str = raw if isinstance(raw, str) else json.dumps(raw, ensure_ascii=False)
            if level == DegradationLevel.OUTPUTS_CLIPPED:
                copy["content"] = _clip_head_tail(raw_str, clip_chars)
            else:
                copy["content"] = f"[tool output omitted: {len(raw_str)} chars]"
        elif role == "assistant" and level == DegradationLevel.OUTPUTS_REMOVED and isinstance(copy.get("tool_calls"), list):
            clipped_calls = []
            for tc in copy["tool_calls"]:
                tc_copy = dict(tc)
                fn = tc_copy.get("function")
                if isinstance(fn, dict) and isinstance(fn.get("arguments"), str) and len(fn["arguments"]) > 400:
                    tc_copy["function"] = {**fn, "arguments": _clip_head_tail(fn["arguments"], 400)}
                clipped_calls.append(tc_copy)
            copy["tool_calls"] = clipped_calls
        rendered.append(copy)
    return rendered


def flatten_and_drop_oldest(
    messages: list[dict[str, Any]],
    *,
    target_tokens: int,
    clip_chars: int = DEFAULT_CLIP_CHARS,
    protect_newest: bool = True,
) -> OverflowDegradationResult:
    """Deterministically degrade oldest exchanges one level at a time until <= target_tokens.

    Never splits a tool_call from its tool_result and never omits the newest exchange
    when `protect_newest=True`.
    """
    if target_tokens <= 0:
        raise ValueError("target_tokens must be positive")
    preamble, exchanges = _group_exchanges(messages)
    preamble_tokens = sum(estimate_message_tokens(m) for m in preamble)
    original_tokens = preamble_tokens + sum(
        estimate_message_tokens(m) for ex in exchanges for m in ex
    )
    if not exchanges or original_tokens <= target_tokens:
        return OverflowDegradationResult(
            messages=[dict(m) for m in messages],
            estimated_tokens=original_tokens,
            original_tokens=original_tokens,
            target_tokens=target_tokens,
            exchange_levels=tuple(int(DegradationLevel.WHOLE) for _ in exchanges),
            omitted_exchanges=0,
        )

    n = len(exchanges)
    levels = [DegradationLevel.WHOLE] * n
    rendered = [_render_exchange(ex, DegradationLevel.WHOLE, clip_chars=clip_chars) for ex in exchanges]
    ex_tokens = [sum(estimate_message_tokens(m) for m in grp) for grp in rendered]
    current_total = preamble_tokens + sum(ex_tokens)

    # Progressively degrade oldest-first through levels 1 -> 4.
    for target_level in (
        DegradationLevel.OUTPUTS_CLIPPED,
        DegradationLevel.OUTPUTS_REMOVED,
        DegradationLevel.USER_ONLY,
        DegradationLevel.OMITTED,
    ):
        if current_total <= target_tokens:
            break
        for idx in range(n):
            if current_total <= target_tokens:
                break
            if protect_newest and idx == n - 1 and target_level == DegradationLevel.OMITTED:
                continue
            if levels[idx] >= target_level:
                continue
            new_grp = _render_exchange(exchanges[idx], target_level, clip_chars=clip_chars)
            new_tok = sum(estimate_message_tokens(m) for m in new_grp)
            current_total = current_total - ex_tokens[idx] + new_tok
            levels[idx] = target_level
            rendered[idx] = new_grp
            ex_tokens[idx] = new_tok

    final_messages = [dict(m) for m in preamble]
    for grp in rendered:
        final_messages.extend(grp)
    return OverflowDegradationResult(
        messages=final_messages,
        estimated_tokens=current_total,
        original_tokens=original_tokens,
        target_tokens=target_tokens,
        exchange_levels=tuple(int(lv) for lv in levels),
        omitted_exchanges=sum(1 for lv in levels if lv == DegradationLevel.OMITTED),
    )


def shrink_for_retry(
    messages: list[dict[str, Any]],
    *,
    budget_tokens: int,
    attempt: int,
    clip_chars: int = DEFAULT_CLIP_CHARS,
) -> OverflowDegradationResult:
    """Apply progressive SHRINK_STEPS (0.85 -> 0.70 -> 0.50 -> 0.35) on overflow retry."""
    idx = max(0, min(int(attempt), len(SHRINK_STEPS) - 1))
    scaled_target = max(256, int(budget_tokens * SHRINK_STEPS[idx]))
    return flatten_and_drop_oldest(messages, target_tokens=scaled_target, clip_chars=clip_chars)


__all__ = [
    "DEFAULT_CLIP_CHARS",
    "DegradationLevel",
    "OverflowDegradationResult",
    "SHRINK_STEPS",
    "estimate_message_tokens",
    "estimate_text_tokens",
    "flatten_and_drop_oldest",
    "shrink_for_retry",
]
