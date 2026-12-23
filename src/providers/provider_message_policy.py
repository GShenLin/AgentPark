from __future__ import annotations

from dataclasses import dataclass
from typing import Any
from uuid import uuid4


RUNTIME_INSTRUCTION_KIND = "runtime_instruction"
MID_TURN_USER_INPUT_KIND = "mid_turn_user_input"
MESSAGE_KIND_FIELD = "_agentpark_message_kind"
TOOL_BATCH_ID_FIELD = "_agentpark_tool_batch_id"
TOOL_RECEIPT_ID_FIELD = "_agentpark_tool_receipt_id"


@dataclass(frozen=True)
class ProviderMessagePolicy:
    """Resolve AgentPark message semantics into provider protocol roles."""

    instruction_role: str

    @classmethod
    def from_config(cls, config: object) -> "ProviderMessagePolicy":
        provider_config = config if isinstance(config, dict) else {}
        responses_api = provider_config.get("responsesApi", False)
        if not isinstance(responses_api, bool):
            raise ValueError("provider.responsesApi must be a boolean.")
        return cls(instruction_role="developer" if responses_api else "system")

    def runtime_instruction_message(self, content: Any, **kwargs: Any) -> dict[str, Any]:
        reserved_fields = {"role", "content", MESSAGE_KIND_FIELD}.intersection(kwargs)
        if reserved_fields:
            fields = ", ".join(sorted(reserved_fields))
            raise ValueError(f"runtime instruction fields are policy-owned and cannot be overridden: {fields}")
        message = {
            "role": self.instruction_role,
            "content": content,
            MESSAGE_KIND_FIELD: RUNTIME_INSTRUCTION_KIND,
        }
        message.update(kwargs)
        return message

    def normalize_messages(self, messages: object) -> list[dict[str, Any]]:
        normalized: list[dict[str, Any]] = []
        for message in messages if isinstance(messages, list) else []:
            if not isinstance(message, dict):
                continue
            item = dict(message)
            message_kind = str(item.pop(MESSAGE_KIND_FIELD, "") or "").strip().lower()
            item.pop(TOOL_BATCH_ID_FIELD, None)
            item.pop(TOOL_RECEIPT_ID_FIELD, None)
            role = str(item.get("role") or "").strip().lower()
            if message_kind == RUNTIME_INSTRUCTION_KIND or role in {"system", "developer"}:
                # System and developer are provider-specific representations of
                # the same AgentPark instruction semantics. Normalize both
                # directions so restored history remains valid after switching
                # between Responses and Chat Completions providers.
                item["role"] = self.instruction_role
            normalized.append(item)
        return normalized

    @staticmethod
    def is_instruction_message(message: object) -> bool:
        if not isinstance(message, dict):
            return False
        message_kind = str(message.get(MESSAGE_KIND_FIELD) or "").strip().lower()
        if message_kind == RUNTIME_INSTRUCTION_KIND:
            return True
        return str(message.get("role") or "").strip().lower() in {"system", "developer"}

    @staticmethod
    def is_mid_turn_user_message(message: object) -> bool:
        if not isinstance(message, dict):
            return False
        return str(message.get(MESSAGE_KIND_FIELD) or "").strip().lower() == MID_TURN_USER_INPUT_KIND

    @staticmethod
    def new_tool_batch_id() -> str:
        return uuid4().hex

    @staticmethod
    def new_tool_receipt_id() -> str:
        return uuid4().hex

    @staticmethod
    def tool_batch_id(message: object) -> str:
        if not isinstance(message, dict):
            return ""
        return str(message.get(TOOL_BATCH_ID_FIELD) or "").strip()

    @staticmethod
    def tool_receipt_id(message: object) -> str:
        if not isinstance(message, dict):
            return ""
        return str(message.get(TOOL_RECEIPT_ID_FIELD) or "").strip()

    @staticmethod
    def is_tool_warning_message(message: object) -> bool:
        if not isinstance(message, dict):
            return False
        return bool(ProviderMessagePolicy.tool_receipt_id(message)) and ProviderMessagePolicy.is_instruction_message(
            message
        )

    @staticmethod
    def tool_receipt_ids_in_messages(messages: object) -> set[str]:
        if not isinstance(messages, list):
            return set()
        receipt_ids: set[str] = set()
        for message in messages:
            if not isinstance(message, dict):
                continue
            if str(message.get("role") or "").strip().lower() not in {"tool", "function"}:
                continue
            receipt_id = ProviderMessagePolicy.tool_receipt_id(message)
            if receipt_id:
                receipt_ids.add(receipt_id)
        return receipt_ids

    @staticmethod
    def is_tool_warning_for_receipt_ids(message: object, receipt_ids: set[str]) -> bool:
        if not isinstance(message, dict) or not receipt_ids:
            return False
        return (
            ProviderMessagePolicy.is_tool_warning_message(message)
            and ProviderMessagePolicy.tool_receipt_id(message) in receipt_ids
        )

    @staticmethod
    def tag_tool_batch_assistant_message(messages: object, executions: object, batch_id: str) -> None:
        if not batch_id or not isinstance(messages, list) or not messages:
            return
        candidate = messages[-1]
        if not isinstance(candidate, dict) or ProviderMessagePolicy.tool_batch_id(candidate):
            return
        if str(candidate.get("role") or "").strip().lower() != "assistant":
            return
        execution_list = executions if isinstance(executions, list) else []
        if not execution_list:
            return
        tool_calls = candidate.get("tool_calls")
        if isinstance(tool_calls, list) and len(tool_calls) == len(execution_list):
            call_ids = [
                str(item.get("id") or item.get("call_id") or "").strip() if isinstance(item, dict) else ""
                for item in tool_calls
            ]
            expected_ids = [str(getattr(ex, "call_id", "") or "").strip() for ex in execution_list]
            if call_ids == expected_ids:
                candidate[TOOL_BATCH_ID_FIELD] = batch_id
            return
        parts = candidate.get("parts")
        if isinstance(parts, list):
            part_names = [
                str(part["functionCall"].get("name") or "").strip()
                for part in parts
                if isinstance(part, dict) and isinstance(part.get("functionCall"), dict)
            ]
            expected_names = [str(getattr(ex, "func_name", "") or "").strip() for ex in execution_list]
            if part_names and part_names == expected_names:
                candidate[TOOL_BATCH_ID_FIELD] = batch_id

    @staticmethod
    def record_tagged_message(
        runtime: Any,
        callback: Any,
        *args: Any,
        batch_id: str,
        receipt_id: str = "",
        **kwargs: Any,
    ) -> Any:
        messages = getattr(runtime, "messages", None)
        before_len = len(messages) if isinstance(messages, list) else -1
        result = callback(*args, **kwargs)
        target = result if isinstance(result, dict) else None
        if target is None and isinstance(messages, list) and len(messages) == before_len + 1:
            if isinstance(messages[-1], dict):
                target = messages[-1]
        if target is not None:
            if batch_id:
                target[TOOL_BATCH_ID_FIELD] = batch_id
            if receipt_id:
                target[TOOL_RECEIPT_ID_FIELD] = receipt_id
        return result


class ProviderMessagePolicyMixin:
    """Agent-side API for provider-neutral runtime instruction messages."""

    def RuntimeInstructionMessage(self, content: Any, **kwargs: Any) -> dict[str, Any]:
        return self._provider_message_policy().runtime_instruction_message(content, **kwargs)

    def RuntimeInstruction(self, content: Any, persist: bool = True, **kwargs: Any) -> dict[str, Any]:
        message = self.RuntimeInstructionMessage(content, **kwargs)
        self.messages.append(message)
        if persist and self.internal_memory_enabled:
            self.memory.on_message(message)
        return message

    def _provider_message_policy(self) -> ProviderMessagePolicy:
        return ProviderMessagePolicy.from_config(self.config)

    def _normalize_provider_messages(self, messages: object) -> list[dict[str, Any]]:
        from src.runtime_context.model_context import refresh_execution_messages
        messages = refresh_execution_messages(self, messages if isinstance(messages, list) else [])
        return self._provider_message_policy().normalize_messages(messages)

    def _ensure_runtime_instruction(self, messages: object, content: object) -> list[dict[str, Any]]:
        text = str(content or "").strip()
        current = list(messages) if isinstance(messages, list) else []
        if not text:
            return current
        policy = self._provider_message_policy()
        for message in current:
            if not policy.is_instruction_message(message):
                continue
            if str(message.get("content") or "").strip() == text:
                return current
        instruction = self.RuntimeInstructionMessage(text)
        return self._normalize_provider_messages([instruction, *current])

    def _select_messages_with_memory(self) -> list[dict[str, Any]]:
        memory = getattr(self, "memory", None)
        raw_messages = (
            memory.build_messages_with_memory(self.messages)
            if memory is not None and callable(getattr(memory, "build_messages_with_memory", None))
            else [msg.copy() for msg in self.messages if isinstance(msg, dict)]
        )
        current_messages = [
            message
            for message in raw_messages
            if str(message.get("role") or "").strip().lower() != "assistant_progress"
            and str(message.get("context_policy") or "").strip().lower() != "exclude"
        ]
        from nodes.agent_skill_activation import refresh_skill_messages
        current_messages = refresh_skill_messages(self, current_messages)
        from src.runtime_context.tool_task_context import refresh_tool_task_messages
        current_messages = refresh_tool_task_messages(self, current_messages)
        if not getattr(self, "internal_memory_enabled", False):
            return current_messages

        policy = self._provider_message_policy()
        instruction_messages = []
        last_user_index = -1
        for index, message in enumerate(current_messages):
            if policy.is_instruction_message(message) and not policy.is_tool_warning_message(message):
                instruction_messages.append(message)
            if message.get("role") == "user" and not policy.is_mid_turn_user_message(message):
                last_user_index = index

        if last_user_index == -1:
            non_instruction = [
                message
                for message in current_messages
                if not (policy.is_instruction_message(message) and not policy.is_tool_warning_message(message))
            ]
            return instruction_messages + non_instruction

        tail = [
            message
            for message in current_messages[last_user_index:]
            if not (policy.is_instruction_message(message) and not policy.is_tool_warning_message(message))
        ]
        return instruction_messages + tail

    def _get_messages_with_memory(self) -> list[dict[str, Any]]:
        return self._normalize_provider_messages(self._select_messages_with_memory())
