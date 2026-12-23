"""Multi-layer tool loop & stagnation detector with write-invalidation, ping-pong & jitter detection."""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
from dataclasses import dataclass
from typing import Any

from src.tool.tool_call_protocol import ToolCallEnvelope
from src.tool.tool_call_protocol import ToolCallExecution
from src.tool.tool_call_protocol import ensure_json_text


LOOP_GUARDED_TOOLS = {"rg_list_files", "rg_search_text"}

_WRITE_TOOLS = frozenset({
    "write_file",
    "apply_patch",
    "edit_file",
    "delete_file",
    "rename_file",
    "move_file",
    "create_file",
    "mkdir",
    "save_file",
})
_WRITE_VERBS = ("write", "edit", "patch", "delete", "remove", "create", "update", "save", "rename", "move", "install")
_EXC_RE = re.compile(r"\b([A-Z][A-Za-z0-9_]{2,40}(?:Error|Exception|Warning))\b")
_HTTP_RE = re.compile(r"\bHTTP\s+([45]\d\d)\b|\bstatus[_\s]*code[:=\s]+([45]\d\d)\b", re.IGNORECASE)
_TOKEN_RE = re.compile(r"[a-z0-9_./:-]{2,}", re.IGNORECASE)


@dataclass(frozen=True)
class ToolLoopDecision:
    blocked: bool
    reason: str = ""
    policy: str = "repeated_tool_signature_guard"
    signature: str = ""
    repeat_count: int = 0
    previous_call_id: str = ""
    action: str = "allow"  # "allow" | "warn" | "hard_stop"


class ToolLoopGuard:
    """Tracks all tool calls across a turn with write-epoch invalidation and multi-layer stagnation checks."""

    def __init__(self, *, warn_limit: int = 3, hard_limit: int = 4) -> None:
        self._lock = threading.Lock()
        self._history: list[dict[str, Any]] = []
        self._by_call_id: dict[str, dict[str, Any]] = {}
        self._write_epoch: int = 0
        self._warn_limit = max(2, int(warn_limit))
        self._hard_limit = max(self._warn_limit + 1, int(hard_limit))

    @property
    def write_epoch(self) -> int:
        with self._lock:
            return self._write_epoch

    def inspect_and_record(self, call: ToolCallEnvelope) -> ToolLoopDecision:
        if not isinstance(call, ToolCallEnvelope):
            return ToolLoopDecision(blocked=False)
        tool_name = str(call.name or "").strip()
        if not tool_name:
            return ToolLoopDecision(blocked=False)

        with self._lock:
            entry = _history_entry(call, write_epoch=self._write_epoch)
            decision = self._decision_for_entry(entry)
            self._history.append(entry)
            self._by_call_id[entry["call_id"]] = entry
            if len(self._history) > 48:
                dropped = self._history.pop(0)
                self._by_call_id.pop(dropped["call_id"], None)
        return decision

    def record_results(self, executions: list[ToolCallExecution]) -> None:
        """Record tool outcomes so error signatures, result hashes, and write-epoch invalidation stay exact."""
        if not executions:
            return
        with self._lock:
            for ex in executions:
                if not isinstance(ex, ToolCallExecution):
                    continue
                entry = self._by_call_id.get(ex.call_id)
                err_sig = _extract_error_signature(ex)
                res_hash = hashlib.sha256(str(ex.cleaned_result or "").encode("utf-8", errors="ignore")).hexdigest()[:16]
                if entry is not None:
                    entry["error_signature"] = err_sig
                    entry["result_hash"] = res_hash
                    entry["status"] = ex.status
                if not err_sig and ex.status not in {"error", "exception", "blocked", "rejected", "stopped"}:
                    if _is_mutating_tool(ex.func_name):
                        self._write_epoch += 1

    def _decision_for_entry(self, entry: dict[str, Any]) -> ToolLoopDecision:
        tool = entry["tool"]
        if tool in LOOP_GUARDED_TOOLS:
            rg_decision = self._check_rg_rules(entry)
            if rg_decision.blocked:
                return rg_decision

        # Layer 2: Exact repeat within the same write_epoch (write invalidation prevents edit-test false positives).
        epoch_same = [
            prev for prev in self._history
            if prev["write_epoch"] == entry["write_epoch"] and prev["signature"] == entry["signature"]
        ]
        repeat_count = len(epoch_same) + 1
        if repeat_count >= self._hard_limit:
            return ToolLoopDecision(
                blocked=True,
                action="hard_stop",
                policy="repeated_tool_stagnation",
                reason=f"Tool {tool!r} repeated with identical arguments {repeat_count} times without intervening state changes.",
                signature=entry["signature"],
                repeat_count=repeat_count,
                previous_call_id=epoch_same[-1]["call_id"],
            )
        if repeat_count == self._warn_limit:
            return ToolLoopDecision(
                blocked=False,
                action="warn",
                policy="repeated_tool_stagnation_warn",
                reason=f"Tool {tool!r} has been called {repeat_count} times with identical arguments; change approach or summarize.",
                signature=entry["signature"],
                repeat_count=repeat_count,
                previous_call_id=epoch_same[-1]["call_id"],
            )

        # Layer 3: Period-2 / Period-3 ping-pong cycle with repeating error signature.
        pingpong = self._check_pingpong_cycle(entry)
        if pingpong is not None:
            return pingpong

        # Layer 4: Argument-jitter stagnation (similar args to same tool hitting identical error class).
        jitter = self._check_jitter_stagnation(entry)
        if jitter is not None:
            return jitter

        return ToolLoopDecision(blocked=False, action="allow")

    def _check_rg_rules(self, entry: dict[str, Any]) -> ToolLoopDecision:
        for previous in reversed(self._history):
            if previous.get("write_epoch") != entry.get("write_epoch"):
                continue
            if previous.get("signature") == entry.get("signature"):
                return ToolLoopDecision(
                    blocked=True,
                    action="hard_stop",
                    reason="The same rg tool call was already attempted in this turn.",
                    signature=str(entry.get("signature") or ""),
                    repeat_count=1,
                    previous_call_id=str(previous.get("call_id") or ""),
                )
            if _is_max_results_only_broader_repeat(previous, entry):
                return ToolLoopDecision(
                    blocked=True,
                    action="hard_stop",
                    reason="The rg tool call only increases max_results after an earlier equivalent call.",
                    signature=str(entry.get("signature_without_max_results") or ""),
                    repeat_count=1,
                    previous_call_id=str(previous.get("call_id") or ""),
                )
            if _is_search_glob_broader_repeat(previous, entry):
                return ToolLoopDecision(
                    blocked=True,
                    action="hard_stop",
                    reason="The rg search repeats the same query and root with broader include_globs.",
                    signature=str(entry.get("query_root_signature") or ""),
                    repeat_count=1,
                    previous_call_id=str(previous.get("call_id") or ""),
                )
        return ToolLoopDecision(blocked=False)

    def _check_pingpong_cycle(self, entry: dict[str, Any]) -> ToolLoopDecision | None:
        seq = [*self._history, entry]
        for period in (2, 3):
            if len(seq) < period * 2 + 1:
                continue
            tail = seq[-(period * 2):]
            first_half = [item["tool"] for item in tail[:period]]
            second_half = [item["tool"] for item in tail[period:]]
            if first_half != second_half or len(set(first_half)) < 2:
                continue
            # Only flag ping-pong if at least one tool repeats the SAME error signature across both halves.
            repeating_errors = [
                tail[i].get("error_signature")
                for i in range(period)
                if tail[i].get("error_signature")
                and tail[i].get("error_signature") == tail[i + period - 1 if i == period - 1 else i + period].get("error_signature")
            ]
            # Check exact error match at corresponding offset inside prior completed cycle
            prior_errs = [item.get("error_signature") or "" for item in seq[-(period * 2 + 1):-1]]
            err_counts: dict[str, int] = {}
            for err in prior_errs:
                if err:
                    err_counts[err] = err_counts.get(err, 0) + 1
            stuck_err = next((e for e, c in err_counts.items() if c >= 2), "")
            if not stuck_err and not repeating_errors:
                continue
            return ToolLoopDecision(
                blocked=True,
                action="hard_stop",
                policy="pingpong_error_cycle",
                reason=f"Detected period-{period} ping-pong loop ({' -> '.join(first_half)}) repeating error '{stuck_err}'.",
                signature=f"pingpong:{period}:{'/'.join(first_half)}:{stuck_err}",
                repeat_count=2,
                previous_call_id=tail[0]["call_id"],
            )
        return None

    def _check_jitter_stagnation(self, entry: dict[str, Any]) -> ToolLoopDecision | None:
        same_tool_errors = [
            prev for prev in self._history[-8:]
            if prev["tool"] == entry["tool"] and prev.get("error_signature")
        ]
        if len(same_tool_errors) < 3:
            return None
        last_err = same_tool_errors[-1]["error_signature"]
        matching = [prev for prev in same_tool_errors if prev["error_signature"] == last_err]
        if len(matching) < 3:
            return None
        cur_tokens = entry["arg_tokens"]
        similar = [prev for prev in matching if _jaccard(cur_tokens, prev["arg_tokens"]) >= 0.5]
        if len(similar) < 3:
            return None
        return ToolLoopDecision(
            blocked=True,
            action="hard_stop",
            policy="argument_jitter_stagnation",
            reason=(
                f"Tool {entry['tool']!r} failed {len(similar)} times with minor argument variations "
                f"hitting the same error ({last_err})."
            ),
            signature=f"jitter:{entry['tool']}:{last_err}",
            repeat_count=len(similar) + 1,
            previous_call_id=similar[-1]["call_id"],
        )


def build_tool_loop_blocked_execution(call: ToolCallEnvelope, decision: ToolLoopDecision) -> ToolCallExecution:
    payload = {
        "status": "blocked",
        "retryable": False,
        "policy": decision.policy,
        "stop_reason": "loop_capped",
        "tool": call.name,
        "call_id": call.call_id,
        "previous_call_id": decision.previous_call_id,
        "reason": decision.reason,
        "signature": decision.signature,
        "instruction": (
            "Loop guard stopped this repeated/stagnant tool call. Do not retry the same strategy; "
            "change approach fundamentally, inspect a different artifact, or summarize findings for the user."
        ),
    }
    return ToolCallExecution(
        func_name=call.name,
        call_id=call.call_id,
        cleaned_result=ensure_json_text(payload),
        images=(),
        status="blocked",
        error=decision.reason,
        diagnostics=(decision.policy,),
    )


def _is_mutating_tool(tool_name: str) -> bool:
    low = str(tool_name or "").strip().lower()
    if low in _WRITE_TOOLS:
        return True
    return any(verb in low for verb in _WRITE_VERBS)


def _extract_error_signature(execution: ToolCallExecution) -> str:
    text = str(execution.error or "").strip()
    raw = str(execution.cleaned_result or "")
    if not text and execution.status in {"error", "exception"}:
        text = raw[:400]
    if not text and '"status": "error"' in raw or '"status":"error"' in raw:
        text = raw[:400]
    if not text:
        return ""
    m_exc = _EXC_RE.search(text)
    if m_exc:
        return m_exc.group(1)
    m_http = _HTTP_RE.search(text)
    if m_http:
        return f"HTTP_{m_http.group(1) or m_http.group(2)}"
    first_line = text.splitlines()[0].strip()[:80]
    return re.sub(r"\d+", "#", first_line)


def _jaccard(a: frozenset[str], b: frozenset[str]) -> float:
    if not a and not b:
        return 1.0
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def _history_entry(call: ToolCallEnvelope, *, write_epoch: int) -> dict[str, Any]:
    normalized_args = _normalize_args(call.arguments)
    without_max = dict(normalized_args)
    without_max.pop("max_results", None)
    sig = _stable_json({"tool": call.name, "arguments": normalized_args})
    return {
        "tool": call.name,
        "call_id": call.call_id,
        "write_epoch": write_epoch,
        "arguments": normalized_args,
        "arg_tokens": frozenset(_TOKEN_RE.findall(sig.lower())),
        "signature": sig,
        "signature_without_max_results": _stable_json({"tool": call.name, "arguments": without_max}),
        "query_root_signature": _stable_json({
            "tool": call.name,
            "query": normalized_args.get("query", ""),
            "project_root": normalized_args.get("project_root", ""),
        }),
        "error_signature": "",
        "result_hash": "",
        "status": "",
    }


def _normalize_args(args: dict[str, Any]) -> dict[str, Any]:
    normalized: dict[str, Any] = {}
    for key, value in (args or {}).items():
        if key in {"include_globs", "exclude_globs"}:
            normalized[key] = sorted(
                {str(item or "").replace("\\", "/").strip() for item in value or [] if str(item or "").strip()}
            )
        elif key == "project_root":
            text = str(value or "").strip()
            normalized[key] = os.path.normcase(os.path.abspath(text)) if text else ""
        elif key == "max_results":
            try:
                normalized[key] = int(value)
            except Exception:
                normalized[key] = value
        else:
            normalized[key] = value
    return normalized


def _stable_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _is_max_results_only_broader_repeat(previous: dict[str, Any], current: dict[str, Any]) -> bool:
    if previous.get("tool") != current.get("tool"):
        return False
    if previous.get("signature_without_max_results") != current.get("signature_without_max_results"):
        return False
    previous_max = _as_int((previous.get("arguments") or {}).get("max_results"))
    current_max = _as_int((current.get("arguments") or {}).get("max_results"))
    return current_max is not None and previous_max is not None and current_max >= previous_max


def _is_search_glob_broader_repeat(previous: dict[str, Any], current: dict[str, Any]) -> bool:
    if previous.get("tool") != "rg_search_text" or current.get("tool") != "rg_search_text":
        return False
    previous_args = previous.get("arguments") or {}
    current_args = current.get("arguments") or {}
    if previous_args.get("query") != current_args.get("query"):
        return False
    if previous_args.get("project_root", "") != current_args.get("project_root", ""):
        return False
    previous_globs = previous_args.get("include_globs") or []
    current_globs = current_args.get("include_globs") or []
    return bool(previous_globs) and _is_broad_glob_set(current_globs)


def _is_broad_glob_set(globs: list[str]) -> bool:
    if not globs:
        return True
    broad = {"*", "**", "**/*", "*.*", "**/*.*"}
    return all(str(item or "").strip().replace("\\", "/").strip("./") in broad for item in globs)


def _as_int(value: Any) -> int | None:
    try:
        return int(value)
    except Exception:
        return None
