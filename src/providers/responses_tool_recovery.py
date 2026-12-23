"""Runtime-owned continuation after a failed stream with dispatched tools."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from src.providers.openai_retry_policy import OpenAIRetryPolicy, OpenAIRetryState
from src.providers.provider_errors import ProviderHttpError
from src.providers.responses_item_runtime import ResponsesItemLevelToolRunner
from src.providers.responses_stream_recovery import ResponsesToolsInterrupted
from src.providers.tool_call_execution import ToolCallItem
from src.tool.tool_call_protocol import ToolCallExecution, to_openai_tool_call


@dataclass(frozen=True)
class RecoveredToolResults:
    calls: list[ToolCallItem]
    executions: list[ToolCallExecution]
    continuation_items: list[dict[str, Any]]
    notice: dict[str, Any]
    response_id: str
    interruption: ResponsesToolsInterrupted

    def wait_for_model(self, runtime, headers: dict[str, str]) -> None:
        recovery = self.interruption.recovery
        if recovery is None:
            return
        error = self.interruption.error
        if not isinstance(error, ProviderHttpError):
            raise TypeError("Model recovery requires a provider HTTP or stream failure")
        try:
            recovery.wait(runtime, error, headers=headers)
        except BaseException as exc:
            runtime._record_provider_failure(exc)
            raise


class ResponsesToolRecovery:
    def __init__(self) -> None:
        self._budget: OpenAIRetryState | None = None

    def _next_attempt(self, runtime, error: ResponsesToolsInterrupted) -> tuple[int, int | None] | None:
        if not error.retryable:
            return None
        if error.recovery is not None:
            return error.recovery.attempt + 1, None
        if self._budget is None:
            self._budget = OpenAIRetryState(OpenAIRetryPolicy.from_config(runtime.config), scope="stream")
        decision = self._budget.next_retry()
        return (decision.attempt, decision.max_retries) if decision is not None else None

    def recover(self, runtime, runner: ResponsesItemLevelToolRunner,
                error: ResponsesToolsInterrupted) -> RecoveredToolResults:
        runtime._record_provider_failure(error, terminal=False)
        runtime._emit_responses_notice(stage="openai_responses_tool_recovery_started", payload={
            "response_id": runner.response_id, "error": str(error), "original_request_replayed": False,
        })
        runtime.AssistantProgress("模型响应流中断；正在保留并收集已启动工具的结果，原请求不会重放。")
        try:
            calls, executions = runner.collect_started_tools()
            if not calls or len(calls) != len(executions):
                raise RuntimeError("Cannot recover stream: dispatched tool results are incomplete")
            continuation = runtime._responses_continuation_input_items(
                {"output": runner.completed_output}, calls,
            )
            # A timed-out/cancelled worker may still have side effects, and
            # conflicting duplicate stream calls are protocol-ambiguous. Do not
            # let another model request repeat or reinterpret dispatched work.
            uncertain = [e.call_id for e in executions if e.status in {"timeout", "cancelled"}]
            conflicts = runner.call_conflicts()
            decision = self._next_attempt(runtime, error) if (not uncertain and not conflicts) else None
            if decision is None:
                runtime.Message("assistant", None, tool_calls=[to_openai_tool_call(c) for c in calls])
                runtime._build_responses_followup_items(executions)
                if conflicts:
                    conflict_ids = [c["call_id"] for c in conflicts]
                    reason = f"Conflicting duplicate function_call events: {conflict_ids}"
                elif uncertain:
                    reason = f"Uncertain tool outcomes: {uncertain}"
                else:
                    reason = "Stream recovery not permitted or recovery budget exhausted"
                raise RuntimeError(f"{reason}; completed tool results preserved. {error}") from error
            attempt, limit = decision
            notice = {
                "type": "message", "role": "developer",
                "content": [{"type": "input_text", "text": (
                    "The preceding provider response stream failed and was not completed. "
                    "The recorded tool calls were already dispatched; their results follow in this context. "
                    "Continue from these results. Do not repeat operations merely to recover the failed stream."
                )}],
            }
            runtime._emit_responses_notice(stage="openai_responses_tool_recovery_ready", payload={
                "response_id": runner.response_id, "call_ids": [c.call_id for c in calls],
                "attempt": attempt, "max_recoveries": limit,
                "response_status": "failed", "next_action": "continue_with_tool_results",
            })
            return RecoveredToolResults(calls, executions, continuation, notice, runner.response_id, error)
        except BaseException as exc:
            runner.abort(reason="recovery_failed", error=str(exc))
            runtime._record_provider_failure(exc)
            raise
