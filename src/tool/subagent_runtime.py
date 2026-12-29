"""Lightweight, in-process scoped subagent execution for Agent nodes."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from contextvars import copy_context
import json
import logging
import threading
import time
from typing import Any
import uuid

logger = logging.getLogger(__name__)

from functions.console_session_registry import console_session_scope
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
from src.tool.access_filter import NONDEVELOPER_ROLE
from src.tool.subagent_contract import (
    DEFAULT_TIMEOUT_SEC,
    MAX_BATCH_SIZE,
    MAX_CONCURRENCY,
    MAX_OUTPUT_CHARS,
    MAX_SUBAGENT_DEPTH,
    MAX_TIMEOUT_SEC,
    SUBAGENT_MODES,
    SubagentSpec,
    build_subagent_error_result,
    build_subagent_system_prompt,
    parse_subagent_spec,
)
from src.tool.subagent_roles import (
    SubagentRoleRegistry,
    attach_subagent_tools,
    hydrate_named_role,
    propagate_parent_policies,
)
from src.tool.subagent_tracker import SubagentTracker, current_tool_call_id, subagent_tracker_for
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
        logger.warning("Failed to emit subagent runtime notice %s", stage, exc_info=True)


def execute_subagent(
    spec: SubagentSpec,
    *,
    parent_agent: object,
    cancel_source: object = None,
    parent_tool_call_id: str = "",
    role_registry: SubagentRoleRegistry | None = None,
) -> dict[str, Any]:
    started = time.monotonic()
    subagent_id = f"subagent-{uuid.uuid4().hex[:12]}"
    resolved_parent_call_id = str(parent_tool_call_id or current_tool_call_id() or "").strip()
    parent_cb = getattr(parent_agent, "tool_event_callback", None)
    tracker = subagent_tracker_for(parent_agent)

    def _track(**kwargs: Any) -> None:
        evt = tracker.observe(subagent_id, **kwargs)
        SubagentTracker.emit_to(parent_cb, evt)

    try:
        spec = hydrate_named_role(spec, parent_agent, role_registry)
    except ValueError as exc:
        _track(
            role=spec.role, role_name=spec.role_name, mode=spec.mode,
            parent_tool_call_id=resolved_parent_call_id,
            tool_status="failed", agent_status="failed", error=str(exc),
        )
        return build_subagent_error_result(spec, error=str(exc), subagent_id=subagent_id)

    _track(
        role=spec.role, role_name=spec.role_name, mode=spec.mode,
        parent_tool_call_id=resolved_parent_call_id,
        tool_status="pending", agent_status="queued",
    )

    parent_ctx = get_agent_runtime_context(parent_agent)
    if parent_ctx.subagent_depth >= MAX_SUBAGENT_DEPTH:
        err = f"Subagent recursion depth limit ({MAX_SUBAGENT_DEPTH}) exceeded."
        _track(tool_status="failed", agent_status="failed", error=err)
        return build_subagent_error_result(spec, error=err, subagent_id=subagent_id)
    if spec.mode == "worker" and parent_ctx.access_role == NONDEVELOPER_ROLE:
        err = "Worker subagents require developer access; use mode='research' instead."
        _track(tool_status="failed", agent_status="failed", error=err)
        return build_subagent_error_result(spec, error=err, subagent_id=subagent_id)

    parent_cancel = combine_cancel_sources(cancel_source, cancel_source_from_agent(parent_agent))
    try:
        raise_if_cancel_requested(parent_cancel)
    except CancellationRequested:
        _track(tool_status="failed", agent_status="cancelled", error="Subagent cancelled before start.")
        raise

    timeout_signal = CancellationSignal()
    timed_out = threading.Event()
    timer: threading.Timer | None = None
    target_model = spec.model or ""
    tool_call_lock = threading.Lock()
    tool_call_count = 0
    req_tracker = ProviderRequestTracker()
    host = None

    def _on_timeout() -> None:
        timed_out.set()
        timeout_signal.set()

    def _subagent_tool_event(event: object) -> None:
        nonlocal tool_call_count
        if isinstance(event, dict) and str(event.get("type") or "").strip().lower() == "tool_call_end":
            with tool_call_lock:
                tool_call_count += 1
            SubagentTracker.emit_to(parent_cb, tracker.increment_tool_calls(subagent_id))
        if host is not None and callable(parent_cb) and isinstance(event, dict) and event.get("type") in {"tool_call_start", "tool_call_end"}:
            parent_cb(event)

    try:
        parent_provider_id, parent_model = _resolve_parent_provider_and_model(parent_agent)
        defaults = load_subagent_defaults()
        configured_provider = spec.provider_id or str(defaults.get("provider_id") or "").strip()
        if configured_provider:
            provider_id = configured_provider
            # Never inherit a different provider's model ID when overriding provider_id.
            target_model = spec.model or ("" if spec.provider_id else str(defaults.get("model") or "").strip())
        else:
            provider_id = parent_provider_id
            target_model = spec.model or str(defaults.get("model") or "").strip() or parent_model

        sub_agent_config = AgentConfig(
            run_tools=True,
            mode="chat",
            stream=False,
            thinking=defaults.get("thinking") or None,
            reasoning_effort=spec.reasoning_effort or defaults.get("reasoning_effort") or None,
            reasoning_summary=defaults.get("reasoning_summary") or None,
        )
        timer = threading.Timer(spec.timeout_sec, _on_timeout)
        timer.daemon = True
        combined_cancel = combine_cancel_sources(parent_cancel, timeout_signal)

        _track(tool_status="running", agent_status="running")
        _emit_subagent_notice(
            parent_agent,
            "subagent_started",
            {"subagent_id": subagent_id, "role": spec.role, "role_name": spec.role_name, "mode": spec.mode, "model": target_model},
        )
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
        host = propagate_parent_policies(parent_agent, sub_agent)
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
            provider_request_tracker=req_tracker,
            subagent_depth=parent_ctx.subagent_depth + 1,
        )
        bind_agent_runtime_context(sub_agent, sub_ctx)
        attach_subagent_tools(sub_agent, spec, parent_ctx)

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
        usage_snapshot = req_tracker.snapshot()
        totals = usage_snapshot.get("totals") if isinstance(usage_snapshot, dict) else None
        result: dict[str, Any] = {
            "status": "completed",
            "subagent_id": subagent_id,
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
        if spec.role_name:
            result["role_name"] = spec.role_name
        if isinstance(totals, dict) and totals:
            result["usage"] = {
                key: totals[key]
                for key in ("request_count", "actual_input_tokens", "actual_output_tokens", "actual_total_tokens")
                if key in totals
            }
        _track(
            tool_status="completed",
            agent_status="completed",
            tool_calls_count=tool_call_count,
            summary=output[:240],
        )
        _emit_subagent_notice(
            parent_agent,
            "subagent_completed",
            {"subagent_id": subagent_id, "role": spec.role, "role_name": spec.role_name, "mode": spec.mode, "duration_ms": duration_ms, "tool_calls": tool_call_count},
        )
        return result
    except CancellationRequested:
        if timed_out.is_set():
            duration_ms = round((time.monotonic() - started) * 1000)
            error_msg = f"Subagent timed out after {spec.timeout_sec}s."
            _track(tool_status="failed", agent_status="failed", tool_calls_count=tool_call_count, error=error_msg)
            _emit_subagent_notice(parent_agent, "subagent_failed", {"subagent_id": subagent_id, "role": spec.role, "mode": spec.mode, "error": error_msg})
            return build_subagent_error_result(
                spec, status="timeout", error=error_msg, model=target_model,
                duration_ms=duration_ms, tool_calls=tool_call_count, subagent_id=subagent_id,
            )
        _track(tool_status="failed", agent_status="cancelled", tool_calls_count=tool_call_count, error="Subagent cancelled.")
        raise
    except Exception as exc:
        duration_ms = round((time.monotonic() - started) * 1000)
        error_msg = f"{type(exc).__name__}: {exc}"
        _track(tool_status="failed", agent_status="failed", tool_calls_count=tool_call_count, error=error_msg)
        _emit_subagent_notice(parent_agent, "subagent_failed", {"subagent_id": subagent_id, "role": spec.role, "mode": spec.mode, "error": error_msg})
        return build_subagent_error_result(
            spec, status="error", error=error_msg, model=target_model,
            duration_ms=duration_ms, tool_calls=tool_call_count, subagent_id=subagent_id,
        )
    finally:
        if timer is not None:
            timer.cancel()


def execute_subagents(
    specs: list[SubagentSpec],
    *,
    parent_agent: object,
    cancel_source: object = None,
    max_concurrency: int = MAX_CONCURRENCY,
    parent_tool_call_id: str = "",
    role_registry: SubagentRoleRegistry | None = None,
) -> dict[str, Any]:
    started = time.monotonic()
    total = len(specs)
    workers = max(1, min(total, max_concurrency, MAX_BATCH_SIZE))
    ordered_results: list[dict[str, Any] | None] = [None] * total
    completed_count = 0
    resolved_parent_call_id = str(parent_tool_call_id or current_tool_call_id() or "").strip()

    report_tool_progress({"state": "running", "total": total, "completed": 0, "roles": [s.role for s in specs]})

    if workers == 1:
        for idx, spec in enumerate(specs):
            ordered_results[idx] = execute_subagent(
                spec, parent_agent=parent_agent, cancel_source=cancel_source,
                parent_tool_call_id=resolved_parent_call_id, role_registry=role_registry,
            )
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
                    parent_tool_call_id=resolved_parent_call_id,
                    role_registry=role_registry,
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
