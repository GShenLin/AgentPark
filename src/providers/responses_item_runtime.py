from __future__ import annotations

from concurrent.futures import Future
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeoutError
from typing import Any

from src.providers.responses_stream_events import ResponsesOutputItemDone
from src.providers.responses_stream_events import ResponsesStreamEvent
from src.providers.responses_stream_events import ResponsesResponseCreated
from src.runtime_cancellation import raise_if_cancel_requested
from src.providers.tool_call_execution import execute_tool_call_items_parallel
from src.providers.tool_call_execution import ToolCallItem
from src.tool.tool_call_protocol import build_tool_call_parse_error_execution
from src.tool.tool_call_protocol import ToolCallEnvelope
from src.tool.tool_call_protocol import ToolCallExecution
from src.tool.tool_call_protocol import ToolCallParseFailure
from src.tool.tool_call_protocol import to_openai_tool_call


def _same_tool_call_item(existing: ToolCallItem, incoming: ToolCallItem) -> bool:
    if type(existing) is not type(incoming):
        return False
    if str(getattr(existing, "call_id", "") or "").strip() != str(getattr(incoming, "call_id", "") or "").strip():
        return False
    if str(getattr(existing, "name", "") or "").strip() != str(getattr(incoming, "name", "") or "").strip():
        return False
    if isinstance(existing, ToolCallEnvelope) and isinstance(incoming, ToolCallEnvelope):
        return existing.arguments == incoming.arguments
    if isinstance(existing, ToolCallParseFailure) and isinstance(incoming, ToolCallParseFailure):
        return existing.raw_arguments == incoming.raw_arguments
    return False


class ResponsesItemLevelToolRunner:
    def __init__(self, runtime: Any, *, run_tools: bool) -> None:
        self._runtime = runtime
        self._run_tools = bool(run_tools)
        gate_active = getattr(runtime, "_tool_context_compaction_gate_active_now", None)
        self._defer_tool_execution = bool(callable(gate_active) and gate_active())
        # A device switch needs the complete batch before any side effects start.
        if "switch_execution_device" in (getattr(runtime, "function_map", None) or {}):
            self._defer_tool_execution = True
        self._executor: ThreadPoolExecutor | None = None
        self._items_by_call_id: dict[str, ToolCallItem] = {}
        self._futures_by_call_id: dict[str, Future[ToolCallExecution]] = {}
        self._executions_by_call_id: dict[str, ToolCallExecution] = {}
        self._aborted = False
        self._call_conflicts: list[dict[str, str]] = []
        self.completed_output: list[dict[str, Any]] = []
        self.response_id = ""

    def __call__(self, event: ResponsesStreamEvent) -> None:
        if isinstance(event, ResponsesResponseCreated):
            self.response_id = event.response_id
        if not isinstance(event, ResponsesOutputItemDone):
            return
        if event.function_call is None:
            self.completed_output.append(dict(event.item))
            return
        tool_items = self._parse_output_item(event.item)
        if not tool_items:
            raise RuntimeError("item-level Responses stream produced an unparseable function_call item")
        for item in tool_items:
            call_id = str(getattr(item, "call_id", "") or "").strip()
            if not call_id:
                raise RuntimeError("item-level Responses stream produced a function_call without call_id")
            existing = self._items_by_call_id.get(call_id)
            if existing is not None:
                if not _same_tool_call_item(existing, item):
                    self._record_call_conflict(existing, item)
                continue
            self._items_by_call_id[call_id] = item
            self.completed_output.append(dict(event.item))
            if self._run_tools and not self._defer_tool_execution:
                self._start_tool_item(item)

    def has_started_tools(self) -> bool:
        return bool(self._futures_by_call_id or self._executions_by_call_id)

    def call_conflicts(self) -> list[dict[str, str]]:
        return [dict(entry) for entry in self._call_conflicts]

    def begin_attempt(self) -> None:
        if self.has_started_tools():
            raise RuntimeError("Cannot replay a Responses request after tool dispatch")
        self.response_id = ""
        self.completed_output.clear()
        self._items_by_call_id.clear()
        self._call_conflicts.clear()

    def reconcile_completed_calls(self, function_calls: list[ToolCallItem]) -> list[ToolCallItem]:
        deduped: list[ToolCallItem] = []
        seen_in_completed: dict[str, ToolCallItem] = {}
        for call in function_calls if isinstance(function_calls, list) else []:
            call_id = str(getattr(call, "call_id", "") or "").strip()
            if not call_id:
                deduped.append(call)
                continue
            dispatched = self._items_by_call_id.get(call_id)
            if dispatched is not None and not _same_tool_call_item(dispatched, call):
                self._record_call_conflict(dispatched, call)
                continue
            prior = seen_in_completed.get(call_id)
            if prior is not None:
                if not _same_tool_call_item(prior, call):
                    self._record_call_conflict(prior, call)
                continue
            seen_in_completed[call_id] = dispatched or call
            deduped.append(dispatched or call)

        if self._call_conflicts:
            conflict_ids = [entry["call_id"] for entry in self._call_conflicts]
            if self.has_started_tools():
                calls, executions = self.collect_started_tools()
                self._runtime.Message("assistant", None, persist=False, tool_calls=[to_openai_tool_call(c) for c in calls])
                self._runtime._build_responses_followup_items(executions)
            self.close()
            exc = RuntimeError(
                f"Conflicting duplicate function_call events in Responses stream: {conflict_ids}; "
                "completed tool results preserved."
            )
            self._runtime._record_provider_failure(exc)
            raise exc
        return deduped

    def _record_call_conflict(self, existing: ToolCallItem, incoming: ToolCallItem) -> None:
        conflict = {
            "call_id": str(getattr(existing, "call_id", "") or "").strip(),
            "existing_name": str(getattr(existing, "name", "") or "").strip(),
            "incoming_name": str(getattr(incoming, "name", "") or "").strip(),
            "response_id": self.response_id,
        }
        self._call_conflicts.append(conflict)
        emitter = getattr(self._runtime, "_emit_responses_notice", None)
        if callable(emitter):
            emitter(stage="openai_responses_stream_call_conflict", payload=conflict)

    def collect_started_tools(self) -> tuple[list[ToolCallItem], list[ToolCallExecution]]:
        """Wait for dispatched calls only; never start unexecuted/deferred calls."""
        calls = [item for call_id, item in self._items_by_call_id.items()
                 if call_id in self._futures_by_call_id or call_id in self._executions_by_call_id]
        return calls, self.wait_for_executions(calls)

    def wait_for_executions(self, function_calls: list[ToolCallItem]) -> list[ToolCallExecution]:
        if self._aborted:
            raise RuntimeError("item-level Responses tool runner was aborted before tool results were collected")
        if self._defer_tool_execution:
            return execute_tool_call_items_parallel(
                tool_call_items=function_calls,
                execute_tool_call_envelopes=self._runtime._execute_tool_call_envelopes_parallel,
            )
        executions: list[ToolCallExecution] = []
        for call in function_calls if isinstance(function_calls, list) else []:
            call_id = str(getattr(call, "call_id", "") or "").strip()
            if not call_id:
                raise RuntimeError("item-level Responses continuation requires function_call call_id")
            if call_id not in self._items_by_call_id:
                self._items_by_call_id[call_id] = call
                if self._run_tools:
                    self._start_tool_item(call)
            execution = self._execution_for_call_id(call_id)
            if execution is not None:
                executions.append(execution)
        return executions

    def close(self) -> None:
        if self._executor is not None:
            self._executor.shutdown(wait=False, cancel_futures=True)
            self._executor = None

    def abort(self, *, reason: str, error: str = "") -> dict[str, Any]:
        self._aborted = True
        cancelled = 0
        running = 0
        done = 0
        for future in self._futures_by_call_id.values():
            if future.done():
                done += 1
            elif future.cancel():
                cancelled += 1
            else:
                running += 1
        summary = {
            "reason": str(reason or "aborted"),
            "error": str(error or ""),
            "tool_call_count": len(self._items_by_call_id),
            "future_count": len(self._futures_by_call_id),
            "done_count": done,
            "cancelled_count": cancelled,
            "running_count": running,
            "call_ids": sorted(self._items_by_call_id.keys()),
        }
        emitter = getattr(self._runtime, "_emit_responses_item_level_abort", None)
        if callable(emitter) and (self._items_by_call_id or self._futures_by_call_id):
            emitter(summary)
        self.close()
        return summary

    def _parse_output_item(self, item: dict[str, Any]) -> list[ToolCallItem]:
        _content, function_calls, _response_id = self._runtime._parse_responses_output_envelopes({"output": [item]})
        return function_calls

    def _start_tool_item(self, item: ToolCallItem) -> None:
        call_id = str(getattr(item, "call_id", "") or "").strip()
        if isinstance(item, ToolCallParseFailure):
            self._executions_by_call_id[call_id] = build_tool_call_parse_error_execution(item)
            return
        if call_id in self._futures_by_call_id or call_id in self._executions_by_call_id:
            return
        if self._executor is None:
            self._executor = ThreadPoolExecutor(max_workers=self._resolve_max_workers())
        self._futures_by_call_id[call_id] = self._executor.submit(self._execute_tool_item, item)

    def _execution_for_call_id(self, call_id: str) -> ToolCallExecution | None:
        execution = self._executions_by_call_id.get(call_id)
        if execution is not None:
            return execution
        future = self._futures_by_call_id.get(call_id)
        if future is None:
            return None
        while True:
            raise_if_cancel_requested(self._runtime._cancel_source())
            try:
                execution = future.result(timeout=0.05)
                break
            except FutureTimeoutError:
                if future.done():
                    raise
        self._executions_by_call_id[call_id] = execution
        return execution

    def _execute_tool_item(self, item: ToolCallItem) -> ToolCallExecution:
        executions = execute_tool_call_items_parallel(
            tool_call_items=[item],
            execute_tool_call_envelopes=self._runtime._execute_tool_call_envelopes_parallel,
        )
        if not executions:
            raise RuntimeError("item-level Responses tool execution returned no result")
        return executions[0]

    def _resolve_max_workers(self) -> int:
        resolver = getattr(self._runtime, "_resolve_parallel_workers", None)
        if callable(resolver):
            return max(1, int(resolver(64)))
        return 1
