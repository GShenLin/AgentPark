"""Atomic mid-turn model switching and mode preference preservation for native agents."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, replace
import threading
from typing import Any

from src.provider_feature_matrix import build_provider_feature_matrix


@dataclass(frozen=True)
class MidTurnModelSwitch:
    """Pending model/mode change to take effect on the next LLM round boundary."""

    model_id: str
    provider_id: str | None = None
    provider_config: dict[str, Any] | None = None
    reasoning_effort: str | None = None
    thinking: str | None = None
    web_search: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.model_id, str) or not self.model_id.strip():
            raise ValueError("MidTurnModelSwitch.model_id must be a non-empty string")


class AgentModePreferenceGuard:
    """Pause unsupported mode preferences on model switches and auto-resume when compatible."""

    _TRACKED_FIELDS = ("thinking", "reasoning_effort", "web_search")

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._paused: dict[str, str] = {}

    @property
    def paused_preferences(self) -> dict[str, str]:
        with self._lock:
            return dict(self._paused)

    def resolve_for_provider(
        self,
        current_values: dict[str, Any],
        provider_config: dict[str, Any],
        *,
        explicit_overrides: dict[str, str | None] | None = None,
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        """Adjust mode fields against provider capabilities, returning updated values and notices."""
        features = build_provider_feature_matrix(provider_config)
        overrides = explicit_overrides or {}
        resolved = dict(current_values)
        notices: list[dict[str, Any]] = []

        with self._lock:
            for field in self._TRACKED_FIELDS:
                if field in overrides and overrides[field] is not None:
                    resolved[field] = overrides[field]
                    self._paused.pop(field, None)

                feature_info = features.get(field) or {}
                supported = bool(feature_info.get("supported", True))
                allowed_values = feature_info.get("values")
                value = resolved.get(field)
                value_compatible = supported and (
                    not value
                    or not isinstance(allowed_values, (list, tuple, set))
                    or not allowed_values
                    or value in allowed_values
                )

                if value_compatible:
                    if field in self._paused and not value:
                        candidate = self._paused[field]
                        if (
                            not isinstance(allowed_values, (list, tuple, set))
                            or not allowed_values
                            or candidate in allowed_values
                        ):
                            restored = self._paused.pop(field)
                            resolved[field] = restored
                            notices.append({
                                "event": "preference_resumed",
                                "field": field,
                                "value": restored,
                            })
                else:
                    if isinstance(value, str) and value.strip() and value.strip().lower() not in {"disabled", "none"}:
                        self._paused[field] = value
                        resolved[field] = None
                        notices.append({
                            "event": "preference_paused",
                            "field": field,
                            "paused_value": value,
                        })
        return resolved, notices


class MidTurnModelSwitchSlot:
    """Thread-safe single-slot pending switch queue attached to a native BaseAgent."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._pending: MidTurnModelSwitch | None = None
        self.preference_guard = AgentModePreferenceGuard()

    def queue(self, switch: MidTurnModelSwitch) -> None:
        with self._lock:
            self._pending = switch

    def peek(self) -> MidTurnModelSwitch | None:
        with self._lock:
            return self._pending

    def consume(self) -> MidTurnModelSwitch | None:
        with self._lock:
            pending = self._pending
            self._pending = None
            return pending


_SLOT_BIND_LOCK = threading.Lock()


def _ensure_slot(agent: Any) -> MidTurnModelSwitchSlot:
    with _SLOT_BIND_LOCK:
        slot = getattr(agent, "_mid_turn_model_switch_slot", None)
        if not isinstance(slot, MidTurnModelSwitchSlot):
            slot = MidTurnModelSwitchSlot()
            setattr(agent, "_mid_turn_model_switch_slot", slot)
        return slot


def queue_agent_model_switch(agent: Any, switch: MidTurnModelSwitch) -> None:
    """Queue a model/mode change to apply atomically on the next round of the active turn."""
    _ensure_slot(agent).queue(switch)


def apply_pending_agent_model_switch(agent: Any, invocation: Any) -> tuple[Any, list[dict[str, Any]]]:
    """Apply any pending mid-turn model switch to ``agent`` and ``invocation`` before calling Send()."""
    slot = getattr(agent, "_mid_turn_model_switch_slot", None)
    if not isinstance(slot, MidTurnModelSwitchSlot):
        return invocation, []
    pending = slot.consume()
    if pending is None:
        return invocation, []

    cfg = getattr(agent, "config", None)
    updated_cfg = dict(cfg) if isinstance(cfg, dict) else {}
    if pending.provider_config:
        target_type = str(pending.provider_config.get("type") or "").strip().lower()
        current_type = str(updated_cfg.get("type") or invocation.provider_type or "").strip().lower()
        if target_type and current_type and target_type != current_type and not (
            {target_type, current_type} <= {"openai", "agnes"}
        ):
            raise ValueError(
                f"Cannot hot-switch mid-turn across incompatible provider types ({current_type!r} -> {target_type!r})."
            )
        updated_cfg.update(deepcopy(pending.provider_config))
    updated_cfg["model"] = pending.model_id
    if pending.provider_id:
        agent.provider_name = pending.provider_id
    agent.selected_model_id = pending.model_id
    agent.config = updated_cfg

    effective_type = str(updated_cfg.get("type") or invocation.provider_type or "").strip().lower()
    feature_cfg = {
        **updated_cfg,
        "type": "openai" if effective_type == "agnes" else effective_type,
    }
    send_kwargs = deepcopy(dict(invocation.send_kwargs))
    mapping_send = invocation.mapping.send

    current_mode_values: dict[str, Any] = {}
    for field in AgentModePreferenceGuard._TRACKED_FIELDS:
        target = mapping_send.get(field)
        current_mode_values[field] = send_kwargs.get(target) if target else None

    resolved_modes, notices = slot.preference_guard.resolve_for_provider(
        current_mode_values,
        feature_cfg,
        explicit_overrides={
            "thinking": pending.thinking,
            "reasoning_effort": pending.reasoning_effort,
            "web_search": pending.web_search,
        },
    )
    for field, value in resolved_modes.items():
        target = mapping_send.get(field)
        if not target:
            continue
        if value is None:
            send_kwargs.pop(target, None)
        else:
            send_kwargs[target] = value

    from types import MappingProxyType

    new_invocation = replace(
        invocation,
        provider_id=pending.provider_id or invocation.provider_id,
        send_kwargs=MappingProxyType(send_kwargs),
    )
    agent._agent_invocation = new_invocation
    return new_invocation, notices


def apply_pending_responses_round_switch(
    runtime: Any,
    provider_options: dict[str, Any],
    *,
    web_search_mode: str,
) -> tuple[bool, str]:
    """Apply a queued mid-turn switch between Responses tool rounds and sync request options."""
    slot = getattr(runtime, "_mid_turn_model_switch_slot", None)
    if not isinstance(slot, MidTurnModelSwitchSlot) or slot.peek() is None:
        return False, web_search_mode
    invocation = getattr(runtime, "_agent_invocation", None)
    if invocation is None:
        return False, web_search_mode
    new_invocation, notices = apply_pending_agent_model_switch(runtime, invocation)
    mapping_send = new_invocation.mapping.send
    new_kwargs = new_invocation.send_kwargs
    for field in ("thinking", "reasoning_effort"):
        target = mapping_send.get(field)
        if not target:
            continue
        if target in new_kwargs:
            provider_options[target] = new_kwargs[target]
        else:
            provider_options.pop(target, None)
    web_target = mapping_send.get("web_search")
    next_web_search = web_search_mode
    if web_target:
        next_web_search = str(new_kwargs.get(web_target) or "disabled")
    if notices:
        callback = getattr(runtime, "tool_event_callback", None)
        if callable(callback):
            for notice in notices:
                callback({"type": "runtime_notice", "source": "model_switch", **notice})
    return True, next_web_search


__all__ = [
    "AgentModePreferenceGuard",
    "MidTurnModelSwitch",
    "MidTurnModelSwitchSlot",
    "apply_pending_agent_model_switch",
    "apply_pending_responses_round_switch",
    "queue_agent_model_switch",
]
