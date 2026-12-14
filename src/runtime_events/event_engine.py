from __future__ import annotations

import json
import os
import threading
import time
import uuid
from datetime import datetime
from typing import Any

from pathlib import Path
from src.long_term_memory.store import MemoryStore
from src.node_storage.state_store import _preview_text

from .action_results import context_fragment, notice, truncate_text
from .companion_startup_recovery import CompanionStartupRecovery
from .context_store import RuntimeEventContextStore
from .diagnostics import RuntimeEventDiagnostics
from .event_models import CompiledRule, RuntimeEventEnvelope
from .event_registry import EventConfigError, RuntimeEventRegistryManager
from .event_schema import runtime_event_schema
from .existing_node_dispatch import ACTION as SEND_ACTION
from .file_context import read_node_context_file
from .metrics import RuntimeEventMetrics
from .notice_aggregation import RuntimeNoticeContextAggregator
from .node_dispatch import RuntimeEventNodeDispatch
from .temporary_receiver_cleanup import TemporaryReceiverCleanup
from .workspace_changes import format_changed_files_lines


class RuntimeEventDomain:
    def __init__(self, core: object) -> None:
        self.core = core
        self.metrics = RuntimeEventMetrics()
        self.diagnostics_store = RuntimeEventDiagnostics()
        self.registry = RuntimeEventRegistryManager(core)
        self.context_store = RuntimeEventContextStore(core, self.metrics, self.diagnostics_store)
        self.dispatch = RuntimeEventNodeDispatch(core, self.metrics, self.diagnostics_store)
        self.cleanup = TemporaryReceiverCleanup(core, self.metrics)
        self.startup_recovery = CompanionStartupRecovery(core, self.cleanup, self.metrics)
        self.notice_context = RuntimeNoticeContextAggregator()
        self._dedupe: dict[str, float] = {}
        self._dedupe_lock = threading.Lock()

    def startup(self) -> dict[str, Any]:
        canonical_result = self.startup_recovery.ensure_canonical_companion()
        config_result = self.registry.load_startup()
        recovery_result = self.startup_recovery.run()
        recovery_result["canonical"] = canonical_result
        return {"config": config_result, "companion_recovery": recovery_result}

    def apply_events_config(self, payload: dict | None = None):
        try:
            config = payload.get("config") if isinstance(payload, dict) and "config" in payload else None
            return self.registry.apply(config if isinstance(config, dict) else None)
        except EventConfigError as exc:
            return {"ok": False, "errors": exc.errors}

    def remove_source_rules(self, graph_id: str, node_id: str | None = None) -> dict[str, Any]:
        return self.registry.remove_source_rules(graph_id, node_id)

    def restore_source_rules(self, removed_rules: object) -> dict[str, Any]:
        return self.registry.restore_source_rules(removed_rules)

    def export_source_event_rules(self, graph_id: str, node_id: str) -> dict[str, list[dict[str, Any]]]:
        return self.registry.export_source_event_rules(graph_id, node_id)

    def replace_source_event_rules(self, graph_id: str, node_id: str, source_event_rules: object) -> dict[str, Any]:
        return self.registry.replace_source_event_rules(graph_id, node_id, source_event_rules)

    def copy_source_event_rules(
        self,
        source_graph_id: str,
        source_node_id: str,
        target_graph_id: str,
        target_node_id: str,
    ) -> dict[str, Any]:
        return self.registry.copy_source_event_rules(
            source_graph_id,
            source_node_id,
            target_graph_id,
            target_node_id,
        )

    def delete_configured_event(self, payload: dict | None = None) -> dict[str, Any]:
        body = payload if isinstance(payload, dict) else {}
        raw_handler_index = body.get("handler_index")
        try:
            handler_index = None if raw_handler_index is None else int(raw_handler_index)
            return self.registry.delete_configured_event(
                event=str(body.get("event") or ""),
                graph_id=str(body.get("graph_id") or ""),
                node_id=str(body.get("node_id") or ""),
                handler_index=handler_index,
            )
        except (TypeError, ValueError) as exc:
            return {"ok": False, "error": str(exc)}

    def diagnostics(self):
        active = self.registry.active()
        return {
            "ok": True,
            "enabled": active.enabled,
            "compiled": RuntimeEventRegistryManager._compiled_counts(active),
            "metrics": self.metrics.snapshot(),
            "context_artifacts": self.context_store.snapshot(),
            "diagnostics": self.diagnostics_store.snapshot(),
        }

    def schema(self):
        active = self.registry.active()
        return {
            "ok": True,
            **runtime_event_schema(),
            "targets": {
                "context.produce": list(active.producer_index.keys()),
                "context.append_file": [],
                "notice.write": list(active.notice_index.keys()),
                "node.dispatch": list(active.receiver_group_index.keys()),
                SEND_ACTION: [],
            },
        }

    def has_enabled_rules(self, *, event: str, graph_id: str, node_id: str) -> bool:
        active = self.registry.active()
        if not active.enabled:
            return False
        key = (str(graph_id or "").strip(), str(node_id or "").strip(), str(event or "").strip())
        return bool(active.rule_index.get(key))

    def emit(
        self,
        *,
        event: str,
        graph_id: str,
        node_id: str,
        node_type_id: str,
        trace_id: str | None = "",
        payload: dict | None = None,
        delivery_chain: tuple[str, ...] = (),
    ) -> dict[str, Any]:
        active = self.registry.active()
        if not active.enabled:
            return {"matched": 0, "executed": 0, "artifacts": 0, "deduped": False, "errors": []}
        event_name = str(event or "").strip()
        key = (str(graph_id or "").strip(), str(node_id or "").strip(), event_name)
        rules = active.rule_index.get(key)
        if not rules:
            self.metrics.inc("event_no_match", event=event_name)
            return {"matched": 0, "executed": 0, "artifacts": 0, "deduped": False, "errors": []}

        envelope = RuntimeEventEnvelope(
            event_id=f"evt_{uuid.uuid4().hex}",
            event=event_name,
            ts=datetime.now().astimezone().isoformat(),
            source_graph_id=key[0],
            source_node_id=key[1],
            source_node_type_id=str(node_type_id or "").strip(),
            trace_id=str(trace_id or "").strip(),
            payload=_bounded_payload(payload or {}),
            delivery_chain=delivery_chain,
        )
        self.metrics.inc("event_emitted", event=event_name)
        if self._is_deduped(envelope, active.config):
            self.metrics.inc("event_deduped", event=event_name)
            return {
                "event_id": envelope.event_id,
                "matched": len(rules),
                "executed": 0,
                "artifacts": 0,
                "deduped": True,
                "errors": [],
            }

        errors: list[str] = []
        artifacts = 0
        executed = 0
        for rule in rules:
            if rule.only_when_files_changed and not _envelope_has_file_changes(envelope):
                self.metrics.inc("rule_skipped", event=event_name, action=rule.action)
                continue
            try:
                result = self._execute_rule(rule, envelope)
                executed += 1
                if isinstance(result, list):
                    for item in result:
                        artifacts += self._apply_action_result(item, rule, envelope)
                elif isinstance(result, dict):
                    artifacts += self._apply_action_result(result, rule, envelope)
            except Exception as exc:
                errors.append(f"handler[{rule.handler_index}] {type(exc).__name__}: {exc}")
                self.metrics.inc("action_failed", event=event_name, action=rule.action)
                self.diagnostics_store.record(
                    kind="action_failed",
                    message="runtime event action failed",
                    error=exc,
                    details={
                        "event_id": envelope.event_id,
                        "event": event_name,
                        "handler_index": rule.handler_index,
                        "action": rule.action,
                        "target": rule.target,
                        "source_graph_id": envelope.source_graph_id,
                        "source_node_id": envelope.source_node_id,
                    },
                )
        return {
            "event_id": envelope.event_id,
            "matched": len(rules),
            "executed": executed,
            "artifacts": artifacts,
            "deduped": False,
            "errors": errors,
        }

    def consume_context_fragments(self, *, graph_id: str, node_id: str) -> list[dict[str, str]]:
        fragments = self.context_store.consume_for_node(graph_id, node_id)
        self.notice_context.clear_node(graph_id, node_id)
        if fragments:
            self.metrics.inc("context_injected", count=len(fragments))
        return fragments

    def _execute_rule(self, rule: CompiledRule, envelope: RuntimeEventEnvelope) -> dict[str, Any] | list[dict[str, Any]] | None:
        self.metrics.inc("rule_matched", event=envelope.event, action=rule.action)
        if rule.action == "context.produce":
            return self._produce_context(rule, envelope)
        if rule.action == "context.append_file":
            return self._append_file_context(rule, envelope)
        if rule.action == "notice.write":
            return notice(
                f"{envelope.event} 已在 {envelope.source_graph_id}/{envelope.source_node_id} 触发。",
                level="info",
                title="事件已触发",
            )
        if rule.action == SEND_ACTION:
            if not envelope.payload.get("suppress_dispatch"):
                if rule.delivery is None:
                    raise ValueError("missing compiled node delivery")
                count = rule.delivery.send(self.core, envelope)
                for _ in range(count):
                    self.metrics.inc("existing_node_message_queued", event=envelope.event)
            return None
        if rule.action == "node.dispatch":
            group = self.registry.active().receiver_group_index.get(rule.target)
            if group is None:
                raise ValueError(f"receiver group not found: {rule.target}")
            if bool(envelope.payload.get("suppress_dispatch")):
                return None
            results: list[dict[str, Any]] = []
            for profile_id in rule.params["profile_ids"]:
                safe_profile_id = str(profile_id).strip()
                self.dispatch.enqueue(group=group, envelope=envelope, profile_id=safe_profile_id)
                results.append(
                    {
                        "type": "dispatch_request",
                        "receiver_group": group.group_id,
                        "event": envelope.event,
                        "receiver_graph_id": group.graph_id,
                        "profile_id": safe_profile_id,
                    }
                )
            return results
        return None

    def _append_file_context(self, rule: CompiledRule, envelope: RuntimeEventEnvelope) -> list[dict[str, Any]] | None:
        max_chars = int(rule.params.get("max_chars") or 16000)
        fragments: list[dict[str, Any]] = []
        for configured_path_value in rule.params["paths"]:
            configured_path = str(configured_path_value)
            content = read_node_context_file(
                self.core,
                envelope.source_graph_id,
                envelope.source_node_id,
                configured_path,
                max_chars,
            )
            if not content:
                self.metrics.inc("action_no_result", event=envelope.event, action=rule.action, target=configured_path)
                continue
            fragments.append(
                context_fragment(
                    f"Context file: {configured_path}\n\n{content}",
                    ttl="current_run",
                    priority=str(rule.params.get("priority") or "normal"),
                    role=str(rule.params["role"]),
                )
            )
        return fragments or None

    def _produce_context(self, rule: CompiledRule, envelope: RuntimeEventEnvelope) -> dict[str, Any] | None:
        policy = self.registry.active().config.get("context_policy")
        policy = policy if isinstance(policy, dict) else {}
        max_chars = int(rule.params.get("max_chars") or policy.get("max_fragment_chars") or 8000)
        ttl = str(rule.params.get("ttl") or policy.get("default_ttl") or "next_turn")
        priority = str(rule.params.get("priority") or self.registry.active().producer_index.get(rule.target, {}).get("priority") or "normal")
        content = ""
        if rule.target == "builtin.environment_context":
            content = self._environment_context(envelope)
        elif rule.target == "builtin.tool_failure_context":
            content = self._tool_failure_context(envelope)
        elif rule.target == "builtin.runtime_notice_context":
            aggregation_key, content = self.notice_context.record(envelope)
        elif rule.target == "builtin.work_persisted_context":
            content = self._work_context(envelope, failed=False)
        elif rule.target == "builtin.work_failed_context":
            content = self._work_context(envelope, failed=True)
        content = truncate_text(content, max_chars).strip()
        if not content:
            self.metrics.inc("action_no_result", event=envelope.event, action=rule.action, target=rule.target)
            return None
        if ttl == "persistent":
            return {
                "type": "memory_patch",
                "operation": "upsert",
                "target": {
                    "graph_id": envelope.source_graph_id,
                    "node_id": envelope.source_node_id,
                    "memory": "node_long_term_memory",
                },
                "payload": {
                    "kind": "runtime_event_correction",
                    "title": f"{envelope.event} runtime correction",
                    "lesson": content,
                    "evidence": f"runtime event {envelope.event_id}",
                    "reason": f"runtime event {envelope.event}",
                },
            }
        result = context_fragment(content, ttl=ttl, priority=priority)
        if rule.target == "builtin.runtime_notice_context":
            result["aggregation_key"] = aggregation_key
        return result

    def _apply_action_result(self, result: dict[str, Any] | None, rule: CompiledRule, envelope: RuntimeEventEnvelope) -> int:
        if not isinstance(result, dict):
            return 0
        result_type = str(result.get("type") or "").strip()
        if result_type == "context_fragment":
            fragment_args = {
                "graph_id": envelope.source_graph_id,
                "node_id": envelope.source_node_id,
                "event_id": envelope.event_id,
                "ttl": str(result.get("ttl") or "next_turn"),
                "priority": str(result.get("priority") or "normal"),
                "role": str(result.get("role") or "developer"),
                "content": str(result.get("content") or ""),
                "audit_payload": {"handler_index": rule.handler_index, "event": envelope.event, "target": rule.target},
            }
            aggregation_key = str(result.get("aggregation_key") or "").strip()
            if aggregation_key:
                self.context_store.upsert_fragment(
                    **fragment_args,
                    aggregation_key=aggregation_key,
                )
            else:
                self.context_store.add_fragment(**fragment_args)
            self.metrics.inc("context_artifact_produced", event=envelope.event)
            return 1
        if result_type == "notice":
            self.core.graph_runtime._log_graph_event(
                envelope.source_graph_id,
                "runtime_event_notice",
                alert_id=f"runtime-event:{envelope.event_id}:{rule.handler_index}",
                trace_id=envelope.trace_id,
                node_instance_id=envelope.source_node_id,
                node_name=str(envelope.payload.get("node_name") or envelope.source_node_id),
                runtime_event=envelope.event,
                title=_preview_text(str(result.get("title") or "事件通知"), 200),
                message=_preview_text(str(result.get("message") or ""), 1000),
                level=str(result.get("level") or "info"),
            )
            self.metrics.inc("notice_written", event=envelope.event)
            return 1
        if result_type == "memory_patch":
            self._apply_memory_patch(result, envelope)
            return 1
        if result_type == "dispatch_request":
            self.metrics.inc("dispatch_requested", event=envelope.event)
            return 1
        return 0

    def _apply_memory_patch(self, result: dict[str, Any], envelope: RuntimeEventEnvelope) -> None:
        target = result.get("target") if isinstance(result.get("target"), dict) else {}
        graph_id = str(target.get("graph_id") or envelope.source_graph_id)
        node_id = str(target.get("node_id") or envelope.source_node_id)
        payload = result.get("payload") if isinstance(result.get("payload"), dict) else {}
        if (graph_id, node_id) != (envelope.source_graph_id, envelope.source_node_id):
            raise ValueError("memory patches must target the source node")
        store = MemoryStore(Path(self.core.graph_runtime._node_dir(graph_id, node_id)), graph_id, node_id)
        store.add_note(json.dumps({"event": envelope.event, "trace_id": envelope.trace_id,
                                   "operation": result.get("operation"), "payload": payload}, ensure_ascii=False))
        self.metrics.inc("memory_patch_applied", event=envelope.event)

    def _is_deduped(self, envelope: RuntimeEventEnvelope, config: dict[str, Any]) -> bool:
        policy = config.get("context_policy") if isinstance(config, dict) else {}
        window_ms = int((policy if isinstance(policy, dict) else {}).get("dedupe_window_ms") or 30000)
        if window_ms <= 0:
            return False
        payload = envelope.payload
        raw = json.dumps(
            {
                "event": envelope.event,
                "graph_id": envelope.source_graph_id,
                "node_id": envelope.source_node_id,
                "tool": payload.get("tool_name"),
                "status": payload.get("status"),
                "error": payload.get("error"),
                "message": payload.get("message"),
                "turn_message_id": (
                    payload.get("message_id") or envelope.trace_id
                    if envelope.event in {"OnInput", "WorkPersisted"} else None
                ),
            },
            ensure_ascii=False,
            sort_keys=True,
        )
        now = time.monotonic()
        with self._dedupe_lock:
            expires_at = self._dedupe.get(raw)
            if expires_at is not None and expires_at > now:
                return True
            self._dedupe[raw] = now + window_ms / 1000
            if len(self._dedupe) > 10000:
                self._dedupe = {key: value for key, value in self._dedupe.items() if value > now}
        return False

    @staticmethod
    def _environment_context(envelope: RuntimeEventEnvelope) -> str:
        return "\n".join(
            [
                "Runtime environment context:",
                f"- Graph/node: {envelope.source_graph_id}/{envelope.source_node_id}",
                f"- Node type: {envelope.source_node_type_id}",
                f"- Current time: {envelope.ts}",
                "- Shell: PowerShell on Windows when running in the default local workspace.",
                "- Prefer commands and paths that match the current operating system.",
            ]
        )

    @staticmethod
    def _tool_failure_context(envelope: RuntimeEventEnvelope) -> str:
        payload = envelope.payload
        tool = str(payload.get("tool_name") or payload.get("name") or "tool").strip()
        status = str(payload.get("status") or "failed").strip()
        error = str(payload.get("error") or payload.get("message") or "").strip()
        if not error and status in {"completed", "success", "ok"}:
            return ""
        return "\n".join(
            [
                "Previous tool call needs correction:",
                f"- Tool: {tool}",
                f"- Status: {status}",
                f"- Error: {error[:2000]}",
                "- Adjust the next action based on this concrete runtime failure.",
            ]
        )

    @staticmethod
    def _work_context(envelope: RuntimeEventEnvelope, *, failed: bool) -> str:
        payload = envelope.payload
        if failed:
            return f"Previous work failed: {str(payload.get('error') or payload.get('message') or '')[:2000]}"
        preview = str(payload.get("final_message_preview") or "").strip()
        changed_lines = format_changed_files_lines(payload)
        parts: list[str] = []
        if preview:
            parts.append(f"Previous work was persisted. Final output preview: {preview[:2000]}")
        elif changed_lines:
            parts.append("Previous work was persisted.")
        if changed_lines:
            parts.append("\n".join(changed_lines))
        return "\n".join(parts)


def _envelope_has_file_changes(envelope: RuntimeEventEnvelope) -> bool:
    payload = envelope.payload
    changed_files = payload.get("changed_files")
    if isinstance(changed_files, list) and any(str(item or "").strip() for item in changed_files):
        return True
    return payload.get("has_file_changes") is True


def _bounded_payload(payload: dict[str, Any]) -> dict[str, Any]:
    output: dict[str, Any] = {}
    for key, value in payload.items():
        if isinstance(value, (str, int, float, bool)) or value is None:
            text = value
            if isinstance(value, str):
                text = truncate_text(value, 4000)
            output[str(key)] = text
        elif isinstance(value, dict):
            output[str(key)] = {str(k): truncate_text(v, 1000) for k, v in list(value.items())[:50]}
        elif isinstance(value, list):
            output[str(key)] = [truncate_text(item, 1000) for item in value[:50]]
        else:
            output[str(key)] = truncate_text(value, 1000)
    return output
