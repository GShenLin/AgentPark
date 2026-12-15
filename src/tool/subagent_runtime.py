"""Lightweight, in-process scoped subagent execution for Agent nodes."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from contextvars import copy_context
import json
import threading
import time
from typing import Any

from functions.console_session_registry import console_session_scope
from src.access_policy import nondeveloper_filtered_tools
from src.providers.agent_config import AgentConfig, AgentSendContext
from src.providers.network_recovery import node_network_recovery
from src.runtime_cancellation import (
    CancellationRequested,
    CancellationSignal,
    cancel_source_from_agent,
    combine_cancel_sources,
    raise_if_cancel_requested,
)
from src.runtime_context.agent_runtime_context import (
    AgentRuntimeContext,
    bind_agent_runtime_context,
    get_agent_runtime_context,
)
from src.runtime_context.provider_request_usage import ProviderRequestTracker
from src.subagent_defaults import load_subagent_defaults
from src.tool.access_filter import NONDEVELOPER_ROLE, filter_registered_agent_tools
from src.tool.subagent_contract import (
    DEFAULT_TIMEOUT_SEC,
    MAX_BATCH_SIZE,
    MAX_CONCURRENCY,
    MAX_OUTPUT_CHARS,
    MAX_SUBAGENT_DEPTH,
    MAX_TIMEOUT_SEC,
    RESEARCH_TOOL_MODULES,
    SUBAGENT_MODES,
    WORKER_TOOL_MODULES,
    SubagentSpec,
    build_subagent_error_result,
    build_subagent_system_prompt,
    parse_subagent_spec,
)
from src.tool.tool_event_protocol import RuntimeNoticeEvent
from src.tool.tool_tasks import report_tool_progress, tool_task_scope


def _resolve_parent_provider_and_model(parent_agent: object) -> tuple[str, str]:
    invocation = getattr(parent_agent, "_agent_invocation", None)
    provider_id = str(
        getattr(invocation, "provider_id", "")
        or getattr(parent_agent, "provider_name", "")
        or ""
    ).strip()
    if not provider_id:
        raise RuntimeError("Subagent requires a parent agent created with an active provider.")
    config = getattr(parent_agent, "config", None)
    model_id = str(
        getattr(parent_agent, "selected_model_id", "")
        or (config.get("model") if isinstance(config, dict) else "")
        or ""
    ).strip()
    return provider_id, model_id


def _attach_subagent_tools(sub_agent: object, mode: str, parent_ctx: AgentRuntimeContext) -> None:
    modules = RESEARCH_TOOL_MODULES if mode == "research" else WORKER_TOOL_MODULES
    for module_name in modules:
        sub_agent.addTool(module_name)
    if mode == "worker":
        from src.tool.workspace_exec_tools import workspace_exec, workspace_exec_declaration
        sub_agent.tools.register_external_tool(workspace_exec_declaration, workspace_exec)
    if parent_ctx.access_role == NONDEVELOPER_ROLE:
        filtered = nondeveloper_filtered_tools(parent_ctx.workspace_root or None)
        if filtered:
            filter_registered_agent_tools(sub_agent, filtered)


def _extract_subagent_text(raw: object) -> str:
    if isinstance(raw, str):
        return raw
    if isinstance(raw, dict):
        for key in ("response", "text", "content"):
            value = raw.get(key)
            if isinstance(value, str):
                return value
        return json.dumps(raw, ensure_ascii=False)
    return "" if raw is None else str(raw)


def _emit_subagent_notice(parent_agent: object, stage: str, payload: dict[str, Any]) -> None:
    callback = getattr(parent_agent, "tool_event_callback", None)
    if not callable(callback):
        return
    try:
        callback(
            RuntimeNoticeEvent(
                message=json.dumps(payload, ensure_ascii=False),
                source="subagent",
                stage=stage,
                name=str(payload.get("role") or "subagent"),
            ).to_payload()
        )
    except Exception:
        pass


def execute_subagent(
    spec: SubagentSpec,
    *,
    parent_agent: object,
    cancel_source: object = None,
) -> dict[str, Any]:
    started = time.monotonic()
    parent_ctx = get_agent_runtime_context(parent_agent)
    if parent_ctx.subagent_depth >= MAX_SUBAGENT_DEPTH:
        return build_subagent_error_result(
            spec,
            error=f"Subagent recursion depth limit ({MAX_SUBAGENT_DEPTH}) exceeded.",
        )
    if spec.mode == "worker" and parent_ctx.access_role == NONDEVELOPER_ROLE:
        return build_subagent_error_result(
            spec,
            error="Worker subagents require developer access; use mode='research' instead.",
        )

    parent_cancel = combine_cancel_sources(cancel_source, cancel_source_from_agent(parent_agent))
    raise_if_cancel_requested(parent_cancel)

    parent_provider_id, parent_model = _resolve_parent_provider_and_model(parent_agent)
    defaults = load_subagent_defaults()
    configured_provider = str(defaults.get("provider_id") or "").strip()
    if configured_provider:
        provider_id = configured_provider
        # Never inherit a different provider's model ID when overriding provider_id.
        target_model = spec.model or str(defaults.get("model") or "").strip()
    else:
        provider_id = parent_provider_id
        target_model = spec.model or parent_model

    sub_agent_config = AgentConfig(
        run_tools=True,
        mode="chat",
        stream=False,
        thinking=defaults.get("thinking") or None,
        reasoning_effort=defaults.get("reasoning_effort") or None,
        reasoning_summary=defaults.get("reasoning_summary") or None,
    )

    timeout_signal = CancellationSignal()
    timed_out = threading.Event()

    def _on_timeout() -> None:
        timed_out.set()
        timeout_signal.set()

    timer = threading.Timer(spec.timeout_sec, _on_timeout)
    timer.daemon = True
    combined_cancel = combine_cancel_sources(parent_cancel, timeout_signal)

    _emit_subagent_notice(parent_agent, "subagent_started", {"role": spec.role, "mode": spec.mode, "model": target_model})

    tool_call_count = 0
    tracker = ProviderRequestTracker()

    def _subagent_tool_event(event: object) -> None:
        nonlocal tool_call_count
        if isinstance(event, dict) and str(event.get("type") or "").strip().lower() == "tool_call_end":
            tool_call_count += 1
        if host is not None and isinstance(event, dict) and event.get("type") in {"tool_call_start", "tool_call_end"}:
            parent_agent.tool_event_callback(event)

    try:
        from src.providers import create_agent, send_agent

        sub_agent = create_agent(
            provider_id,
            memory_file_path=None,
            system_prompt=build_subagent_system_prompt(spec, parent_ctx),
            internal_memory_enabled=False,
            model_id=target_model or None,
            agent_config=sub_agent_config,
        )
        sub_agent.cancel_event = combined_cancel
        sub_agent.cancel_check = combined_cancel
        host = getattr(parent_agent, "_agentpark_host", None)
        if host is not None:
            sub_agent._agentpark_host = host
        sub_agent.tool_event_callback = _subagent_tool_event

        sub_ctx = AgentRuntimeContext(
            task_id=parent_ctx.task_id,
            graph_id=parent_ctx.graph_id,
            node_id=parent_ctx.node_id,
            node_type_id=parent_ctx.node_type_id,
            node_directory=parent_ctx.node_directory,
            workspace_root=parent_ctx.workspace_root,
            knowledge_ids=parent_ctx.knowledge_ids,
            working_path=parent_ctx.working_path,
            remote_enabled=parent_ctx.remote_enabled,
            remote_worker_id=parent_ctx.remote_worker_id,
            execution_workspace=dict(parent_ctx.execution_workspace),
            graph_working_path=parent_ctx.graph_working_path,
            shell=parent_ctx.shell,
            sandbox_mode=parent_ctx.sandbox_mode,
            network_access=parent_ctx.network_access,
            approval_policy=parent_ctx.approval_policy,
            client_ip=parent_ctx.client_ip,
            access_role=parent_ctx.access_role,
            provider_request_tracker=tracker,
            subagent_depth=parent_ctx.subagent_depth + 1,
        )
        bind_agent_runtime_context(sub_agent, sub_ctx)
        _attach_subagent_tools(sub_agent, spec.mode, parent_ctx)

        user_prompt = spec.task
        if spec.context:
            user_prompt = f"Background context:\n{spec.context}\n\nAssigned task:\n{spec.task}"
        sub_agent.Message("user", user_prompt, persist=False)

        timer.start()
        with console_session_scope(sub_agent), tool_task_scope(sub_agent), node_network_recovery(
            combined_cancel,
            lambda _notice: None,
            retries=1,
        ):
            raw_output = send_agent(sub_agent, AgentSendContext(run_tools=True))

        full_text = _extract_subagent_text(raw_output).strip()
        truncated = len(full_text) > MAX_OUTPUT_CHARS
        output = full_text[:MAX_OUTPUT_CHARS] if truncated else full_text
        duration_ms = round((time.monotonic() - started) * 1000)
        usage_snapshot = tracker.snapshot()
        totals = usage_snapshot.get("totals") if isinstance(usage_snapshot, dict) else None
        result: dict[str, Any] = {
            "status": "completed",
            "role": spec.role,
            "mode": spec.mode,
            "provider_id": provider_id,
            "model": str(getattr(sub_agent, "selected_model_id", "") or target_model),
            "duration_ms": duration_ms,
            "output": output,
            "output_chars": len(full_text),
            "truncated": truncated,
            "tool_calls": tool_call_count,
        }
        if isinstance(totals, dict) and totals:
            result["usage"] = {
                key: totals[key]
                for key in ("request_count", "actual_input_tokens", "actual_output_tokens", "actual_total_tokens")
                if key in totals
            }
        _emit_subagent_notice(
            parent_agent,
            "subagent_completed",
            {"role": spec.role, "mode": spec.mode, "duration_ms": duration_ms, "tool_calls": tool_call_count},
        )
        return result
    except CancellationRequested:
        if timed_out.is_set():
            duration_ms = round((time.monotonic() - started) * 1000)
            error_msg = f"Subagent timed out after {spec.timeout_sec}s."
            _emit_subagent_notice(parent_agent, "subagent_failed", {"role": spec.role, "mode": spec.mode, "error": error_msg})
            return build_subagent_error_result(
                spec,
                status="timeout",
                error=error_msg,
                model=target_model,
                duration_ms=duration_ms,
                tool_calls=tool_call_count,
            )
        raise
    except Exception as exc:
        duration_ms = round((time.monotonic() - started) * 1000)
        error_msg = f"{type(exc).__name__}: {exc}"
        _emit_subagent_notice(parent_agent, "subagent_failed", {"role": spec.role, "mode": spec.mode, "error": error_msg})
        return build_subagent_error_result(
            spec,
            status="error",
            error=error_msg,
            model=target_model,
            duration_ms=duration_ms,
            tool_calls=tool_call_count,
        )
    finally:
        timer.cancel()


def execute_subagents(
    specs: list[SubagentSpec],
    *,
    parent_agent: object,
    cancel_source: object = None,
    max_concurrency: int = MAX_CONCURRENCY,
) -> dict[str, Any]:
    started = time.monotonic()
    total = len(specs)
    workers = max(1, min(total, max_concurrency, MAX_BATCH_SIZE))
    ordered_results: list[dict[str, Any] | None] = [None] * total
    completed_count = 0

    report_tool_progress({"state": "running", "total": total, "completed": 0, "roles": [s.role for s in specs]})

    if workers == 1:
        for idx, spec in enumerate(specs):
            ordered_results[idx] = execute_subagent(spec, parent_agent=parent_agent, cancel_source=cancel_source)
            completed_count += 1
            report_tool_progress({"state": "running", "total": total, "completed": completed_count})
    else:
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="subagent") as pool:
            future_map = {}
            for idx, spec in enumerate(specs):
                ctx = copy_context()
                future = pool.submit(
                    ctx.run,
                    execute_subagent,
                    spec,
                    parent_agent=parent_agent,
                    cancel_source=cancel_source,
                )
                future_map[future] = idx
            for future in as_completed(future_map):
                idx = future_map[future]
                ordered_results[idx] = future.result()
                completed_count += 1
                report_tool_progress({"state": "running", "total": total, "completed": completed_count})

    final_results = [item for item in ordered_results if item is not None]
    succeeded = sum(1 for item in final_results if item.get("status") == "completed")
    failed = len(final_results) - succeeded
    overall_status = "completed" if failed == 0 else ("partial" if succeeded > 0 else "error")
    return {
        "status": overall_status,
        "total": total,
        "succeeded": succeeded,
        "failed": failed,
        "duration_ms": round((time.monotonic() - started) * 1000),
        "results": final_results,
    }


__all__ = [
    "DEFAULT_TIMEOUT_SEC",
    "MAX_BATCH_SIZE",
    "MAX_CONCURRENCY",
    "MAX_OUTPUT_CHARS",
    "MAX_SUBAGENT_DEPTH",
    "MAX_TIMEOUT_SEC",
    "SUBAGENT_MODES",
    "SubagentSpec",
    "execute_subagent",
    "execute_subagents",
    "parse_subagent_spec",
]
