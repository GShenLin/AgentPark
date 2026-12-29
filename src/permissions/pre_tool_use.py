"""PreToolUse hook pipeline combining shell policy, domain SSRF guard, and pinned command hooks."""
from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
import json
from typing import Any

from src.permissions.domain_policy import DomainPolicy
from src.permissions.policy import PermissionPolicy, UnverifiableShellCommandError, evaluate_shell_command
from src.permissions.pre_tool_use_hooks import (
    DecisionAction,
    PinnedCommandHook,
    PreToolUseDecision,
    PreToolUseEvent,
    PreToolUseHookTrustError,
    compute_hook_sha256,
)
from src.runtime_context.agent_runtime_context import get_agent_runtime_context
from src.tool.tool_arg_validation import lookup_tool_parameter_schema, validate_tool_arguments
from src.tool.tool_call_protocol import ToolCallEnvelope, ensure_json_text
from src.tool.tool_execution_result import ToolExecutionResult, build_error_result

SHELL_TOOL_NAMES = frozenset({
    "execute_console_command",
    "workspace_exec",
    "start_console_session",
    "run_console_command",
    "run_analysis_verification",
})
URL_ARG_KEYS = frozenset({
    "url",
    "uri",
    "endpoint",
    "href",
    "urls",
    "uris",
    "endpoints",
    "target_url",
    "webhook_url",
})
_CURL_DANGEROUS_FLAGS = frozenset({"-L", "--location", "--next", "--resolve", "--connect-to", "-K", "--config"})


def _iter_url_candidates(value: Any, *, tool_name: str = "") -> Iterable[str]:
    if isinstance(value, dict):
        for key, item in value.items():
            k = str(key).strip().lower()
            if k in URL_ARG_KEYS or k.endswith("_url") or k.endswith("_uri"):
                if isinstance(item, str) and item.strip():
                    yield item
                elif isinstance(item, (list, tuple)):
                    for elem in item:
                        if isinstance(elem, str) and elem.strip():
                            yield elem
            if tool_name == "execute_curl_command" and k == "extra_args" and isinstance(item, (list, tuple)):
                for elem in item:
                    if isinstance(elem, str):
                        tok = elem.strip()
                        if "://" in tok:
                            yield tok
            if isinstance(item, (dict, list, tuple)):
                yield from _iter_url_candidates(item, tool_name=tool_name)
    elif isinstance(value, (list, tuple)):
        for item in value:
            if isinstance(item, (dict, list, tuple)):
                yield from _iter_url_candidates(item, tool_name=tool_name)


def _iter_shell_commands(event: PreToolUseEvent) -> Iterable[str]:
    args = event.arguments
    if not isinstance(args, dict):
        return
    if "command" in args and isinstance(args["command"], str) and args["command"].strip():
        yield args["command"]
    if event.tool_name in SHELL_TOOL_NAMES:
        for key in ("cmd", "script"):
            val = args.get(key)
            if isinstance(val, str) and val.strip():
                yield val
    if event.tool_name == "workspace_exec" and isinstance(args.get("stages"), list):
        for stage in args["stages"]:
            ops = stage.get("operations") if isinstance(stage, dict) else None
            if not isinstance(ops, list):
                continue
            for op in ops:
                if not isinstance(op, dict) or op.get("kind") != "run_command":
                    continue
                op_args = op.get("arguments")
                if not isinstance(op_args, dict):
                    continue
                cmd = op_args.get("command")
                if isinstance(cmd, str) and cmd.strip():
                    yield cmd
                elif cmd is not None:
                    yield "$(unverifiable_ref_command)"
    if event.tool_name == "run_analysis_verification" and isinstance(args.get("gates"), dict):
        for gate_list in args["gates"].values():
            if not isinstance(gate_list, list):
                continue
            for gate in gate_list:
                if isinstance(gate, dict) and isinstance(gate.get("command"), str) and gate["command"].strip():
                    yield gate["command"]


class PreToolUsePipeline:
    """Ordered PreToolUse gate chaining shell policy, domain policy, and pinned external hooks."""

    def __init__(
        self,
        *,
        policy: PermissionPolicy | None = None,
        domain_policy: DomainPolicy | None = None,
        hooks: Sequence[PinnedCommandHook | Callable[[PreToolUseEvent], PreToolUseDecision]] = (),
        unattended: bool = False,
        ignore_case: bool = False,
    ) -> None:
        self.policy = policy
        self.domain_policy = domain_policy
        self.hooks = tuple(hooks)
        self.unattended = bool(unattended)
        self.ignore_case = bool(ignore_case)

    def _evaluate_shell_stage(self, event: PreToolUseEvent) -> PreToolUseDecision:
        if self.policy is None:
            return PreToolUseDecision(decision="continue")
        for command in _iter_shell_commands(event):
            try:
                dec = evaluate_shell_command(
                    self.policy, command, unattended=self.unattended, ignore_case=self.ignore_case,
                )
            except UnverifiableShellCommandError as exc:
                return PreToolUseDecision(decision="deny", reason=str(exc), source="shell_policy")
            if dec.effect == "deny":
                rule_info = f" (rule: {dec.matched_rule.resource})" if dec.matched_rule is not None else ""
                return PreToolUseDecision(
                    decision="deny",
                    reason=f"Shell command denied by policy{rule_info}: {command.strip()}",
                    source="shell_policy",
                )
        return PreToolUseDecision(decision="continue")

    def _evaluate_domain_stage(self, event: PreToolUseEvent) -> PreToolUseDecision:
        if self.domain_policy is None:
            return PreToolUseDecision(decision="continue")
        checker = getattr(self.domain_policy, "check_url", None) or getattr(self.domain_policy, "evaluate", None)
        if not callable(checker):
            return PreToolUseDecision(
                decision="deny",
                reason="Configured domain_policy lacks evaluate/check_url method (fail-closed).",
                source="domain_policy",
            )
        if event.tool_name == "execute_curl_command" and isinstance(event.arguments, dict):
            extra_args = event.arguments.get("extra_args")
            if isinstance(extra_args, (list, tuple)):
                for raw_arg in extra_args:
                    tok = str(raw_arg or "").strip()
                    flag = tok.split("=", 1)[0]
                    if flag in _CURL_DANGEROUS_FLAGS:
                        return PreToolUseDecision(
                            decision="deny",
                            reason=f"Curl flag {flag!r} is disallowed when domain policy is active.",
                            source="domain_policy",
                        )
        for raw_url in _iter_url_candidates(event.arguments, tool_name=event.tool_name):
            try:
                dec = checker(raw_url)
            except Exception as exc:
                return PreToolUseDecision(decision="deny", reason=f"Domain policy check failed for {raw_url!r}: {exc}", source="domain_policy")
            if not getattr(dec, "allowed", False):
                reason = str(getattr(dec, "reason", "") or f"URL {raw_url!r} denied by domain policy.")
                return PreToolUseDecision(decision="deny", reason=reason, source="domain_policy")
        return PreToolUseDecision(decision="continue")

    def _evaluate_hook(
        self,
        hook: PinnedCommandHook | Callable[[PreToolUseEvent], PreToolUseDecision],
        event: PreToolUseEvent,
    ) -> PreToolUseDecision:
        if isinstance(hook, PinnedCommandHook):
            try:
                return hook.evaluate(event)
            except PreToolUseHookTrustError as exc:
                return PreToolUseDecision(decision="deny", reason=str(exc), source=f"hook:{hook.key or 'unnamed'}")
        if callable(hook):
            try:
                result = hook(event)
            except Exception as exc:
                return PreToolUseDecision(decision="deny", reason=f"PreToolUse hook raised {type(exc).__name__}: {exc}", source="hook:callable")
            if not isinstance(result, PreToolUseDecision):
                return PreToolUseDecision(decision="deny", reason=f"PreToolUse hook returned invalid decision type {type(result).__name__}.", source="hook:callable")
            return result
        return PreToolUseDecision(decision="deny", reason=f"Unsupported PreToolUse hook object {type(hook).__name__}.", source="hook:unknown")

    def evaluate(self, event: PreToolUseEvent) -> PreToolUseDecision:
        current_event = event
        rewritten = False
        last_reason = ""
        last_source = ""

        for builtin_stage in (self._evaluate_shell_stage, self._evaluate_domain_stage):
            dec = builtin_stage(current_event)
            if dec.decision == "deny":
                return dec

        for hook in self.hooks:
            dec = self._evaluate_hook(hook, current_event)
            if dec.decision == "deny":
                return dec
            if dec.decision == "rewrite":
                assert dec.updated_input is not None
                current_event = current_event.with_arguments(dec.updated_input)
                rewritten = True
                last_reason = dec.reason
                last_source = dec.source
                for builtin_stage in (self._evaluate_shell_stage, self._evaluate_domain_stage):
                    recheck = builtin_stage(current_event)
                    if recheck.decision == "deny":
                        return recheck

        if rewritten:
            return PreToolUseDecision(
                decision="rewrite",
                reason=last_reason,
                updated_input=dict(current_event.arguments),
                rewritten=True,
                source=last_source,
            )
        return PreToolUseDecision(decision="continue")


def resolve_pre_tool_use_pipeline(agent: object, host: object = None) -> PreToolUsePipeline | None:
    """Resolve the active PreToolUsePipeline from AgentHost and/or Agent attributes."""
    host_pipeline = getattr(host, "pre_tool_use", None) if host is not None else None
    agent_pipeline = (getattr(agent, "pre_tool_use", None) or getattr(agent, "_pre_tool_use", None)) if agent is not None else None
    policy = getattr(agent, "permission_policy", None) if agent is not None else None
    domain_policy = getattr(agent, "domain_policy", None) if agent is not None else None

    pipelines: list[PreToolUsePipeline] = []
    if isinstance(host_pipeline, PreToolUsePipeline):
        pipelines.append(host_pipeline)
    if isinstance(agent_pipeline, PreToolUsePipeline) and agent_pipeline is not host_pipeline:
        pipelines.append(agent_pipeline)

    if not pipelines:
        return None if (policy is None and domain_policy is None) else PreToolUsePipeline(policy=policy, domain_policy=domain_policy)
    if len(pipelines) == 1 and policy is None and domain_policy is None:
        return pipelines[0]

    first = pipelines[0]
    extra_hooks: list[Any] = list(first.hooks)
    merged_policy = first.policy or policy
    merged_domain = first.domain_policy or domain_policy
    for extra in pipelines[1:]:
        extra_hooks.append(extra.evaluate)
    if policy is not None and merged_policy is not policy:
        extra_hooks.append(PreToolUsePipeline(policy=policy).evaluate)
    if domain_policy is not None and merged_domain is not domain_policy:
        extra_hooks.append(PreToolUsePipeline(domain_policy=domain_policy).evaluate)
    return PreToolUsePipeline(
        policy=merged_policy, domain_policy=merged_domain, hooks=tuple(extra_hooks),
        unattended=first.unattended, ignore_case=first.ignore_case,
    )


def build_declined_tool_result(tool_name: str, reason: str, *, source: str = "") -> ToolExecutionResult:
    payload: dict[str, Any] = {
        "status": "declined",
        "tool": tool_name,
        "error": "permission_denied",
        "reason": reason,
        "decline_reason": reason,
        "declined": True,
        "declined_by": "policy",
    }
    if source:
        payload["source"] = source
    return ToolExecutionResult(status="declined", result=json.dumps(payload, ensure_ascii=False), error=reason, tool_name=tool_name)


def run_pre_tool_use_for_call(
    agent: object,
    host: object,
    call: ToolCallEnvelope,
    *,
    tool_declarations: list[dict[str, Any]],
    deferred_declarations: dict[str, dict[str, Any]],
) -> tuple[ToolCallEnvelope, ToolExecutionResult | None]:
    """Run PreToolUsePipeline on a tool call; coerce before check and re-validate on rewrite."""
    pipeline = resolve_pre_tool_use_pipeline(agent, host)
    if pipeline is None:
        return call, None

    schema = lookup_tool_parameter_schema(tool_declarations, deferred_declarations, call.name)
    initial_args = dict(call.arguments)
    if schema is not None:
        coerced, _ = validate_tool_arguments(call.name, initial_args, schema)
        if isinstance(coerced, dict):
            initial_args = coerced

    ctx = get_agent_runtime_context(agent)
    event = PreToolUseEvent(
        tool_name=call.name, tool_call_id=call.call_id, arguments=initial_args,
        cwd=ctx.working_path or "", agent_id=ctx.node_id or "",
        session_id=ctx.task_id or "", is_remote=bool(ctx.remote_enabled),
    )
    decision = pipeline.evaluate(event)
    if decision.decision == "deny":
        return call, build_declined_tool_result(call.name, decision.reason or "Tool call declined by PreToolUse policy.", source=decision.source)

    if decision.rewritten and isinstance(decision.updated_input, dict):
        validated_args, val_error = validate_tool_arguments(call.name, dict(decision.updated_input), schema)
        if val_error:
            return call, build_error_result("invalid_arguments", tool_name=call.name, error=f"PreToolUse rewritten arguments failed validation: {val_error}")
        recheck = pipeline.evaluate(event.with_arguments(validated_args))
        if recheck.decision == "deny":
            return call, build_declined_tool_result(call.name, recheck.reason or "Rewritten tool call declined by PreToolUse policy.", source=recheck.source)
        return ToolCallEnvelope(
            name=call.name, call_id=call.call_id, arguments=validated_args,
            arguments_json=ensure_json_text(validated_args), provider=call.provider, raw=call.raw,
        ), None
    return call, None


__all__ = [
    "DecisionAction",
    "PinnedCommandHook",
    "PreToolUseDecision",
    "PreToolUseEvent",
    "PreToolUseHookTrustError",
    "PreToolUsePipeline",
    "SHELL_TOOL_NAMES",
    "URL_ARG_KEYS",
    "build_declined_tool_result",
    "compute_hook_sha256",
    "resolve_pre_tool_use_pipeline",
    "run_pre_tool_use_for_call",
]
