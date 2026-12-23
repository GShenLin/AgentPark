"""Common graph boundary for real, independently registered Harness nodes."""
from __future__ import annotations

import os

from nodes.agent_message_adapter import append_channel_meta, build_response_metadata_message, extract_channel_meta
from nodes.base_node import BaseNode
from nodes.agent_provider_runtime import stream_callback
from src.config_loader import ConfigLoader
from src.harness.branch_context import build_branch_context_prompt, clear_branch_context_seed
from src.harness.contracts import HarnessContext, HarnessDetachRequested
from src.harness.process_manager import HarnessProcesses
from src.harness.reasoning_config import reasoning_options
from src.message_protocol import build_text_envelope, envelope_text, normalize_envelope
from src.node_storage.node_message_delivery import GROUP_TASK_SOURCES
from src.node_stream_protocol import build_node_response_started
from src.provider_selection_schema import provider_selection_schema
from src.provider_options import build_provider_options_for_support_modes, provider_options_include_private


class HarnessNode(BaseNode):
    harness_id = ""
    provider_reasoning_options = False
    live_user_input = False
    support_modes = ("chat",)
    input_capabilities = ["text", "resource:image", "resource:video", "resource:audio",
                          "resource:doc", "resource:file", "resource:url", "structured", "meta"]
    output_capabilities = ["text", "structured", "tool_call", "meta"]
    common_config_defaults = {
        "working_path": "",
        "completion_popup": BaseNode.common_config_defaults["completion_popup"],
    }
    common_config_schema = {
        "working_path": {
            **BaseNode.common_config_schema["working_path"],
            "description": "Harness working directory; empty uses this node's own workspace.",
        },
        "completion_popup": BaseNode.common_config_schema["completion_popup"],
    }

    def get_config_schema(self, context: dict | None = None) -> dict:
        schema = super().get_config_schema(context)
        provider_id = str((context or {}).get("provider_id") or "").strip()
        providers = ConfigLoader().get_provider_catalog()
        config = providers.get(provider_id, {})
        selection = provider_selection_schema(
            config, provider_options=build_provider_options_for_support_modes(
                set(self.support_modes), providers, include_private=provider_options_include_private(context)),
        )
        supports_native = "auth_mode" in schema
        if supports_native:
            selection = {
                key: {**value, "visible_when": {"field": "auth_mode", "equals": "provider"}}
                for key, value in selection.items()
            }
            ordered = {**selection, "auth_mode": schema["auth_mode"]}
            schema = {**ordered, **{key: value for key, value in schema.items() if key not in ordered}}
        else:
            schema = {**selection, **{key: value for key, value in schema.items() if key not in selection}}
        if self.provider_reasoning_options:
            if (context or {}).get("model"):
                config = {**config, "model": context["model"]}
            reasoning_field = {**self.config_schema["reasoning_effort"], "options": [
                {"value": "", "label": "运行时默认"},
                *[{"value": effort, "label": effort} for effort in reasoning_options(config)],
            ]}
            if supports_native:
                reasoning_field["visible_when"] = {"field": "auth_mode", "equals": "provider"}
            schema["reasoning_effort"] = reasoning_field
        return schema

    def on_input(self, message: object, context: dict | None = None) -> dict:
        ctx = context if isinstance(context, dict) else {}
        input_message = normalize_envelope(message, default_role="user")
        text = envelope_text(input_message).strip()
        if not text:
            raise ValueError(f"{self.name} node input contains no text or representable resource.")
        if (self.harness_id == "acp_agent" and ctx.get("source") in GROUP_TASK_SOURCES
                and isinstance(ctx.get("restart_recovery"), dict)):
            # ACP resumes native history. Keep the recovery instruction out of
            # the persisted envelope and retain the input if the first send failed.
            text = (
                "AgentPark restart recovery: continue the interrupted group turn. "
                "The original input follows for context. Check session history and "
                "resume only unfinished work. Do not repeat completed actions.\n\n" + text
            )
        explicit = str(ctx.get("node_config_path") or "").strip()
        config_path = os.path.abspath(explicit) if explicit else os.path.join(
            os.path.dirname(self._resolve_memory_path(ctx)), "config.json")
        callback = stream_callback(ctx)

        def start_response(messages: list[dict]) -> None:
            if messages and callback:
                callback(build_node_response_started([message["id"] for message in messages],
                    input_trace_id=str(messages[-1].get("trace_id") or "")))

        start_response([input_message])
        if self.live_user_input:
            consume_pending = ctx.get("consume_pending_user_inputs")

            def consume_user_envelopes() -> list[dict]:
                items = consume_pending() if callable(consume_pending) else []
                messages = [normalize_envelope(item["payload"], default_role="user") for item in items]
                consume_group = ctx.get("consume_group_followups")
                if callable(consume_group):
                    messages.extend(normalize_envelope(message, default_role="user") for message in consume_group())
                start_response(messages)
                return messages

            def consume_user_inputs() -> list[str]:
                return [envelope_text(message) for message in consume_user_envelopes()]

            ctx = {**ctx, "consume_user_inputs": consume_user_inputs}
            if self.harness_id == "acp_agent":
                ctx["consume_user_envelopes"] = consume_user_envelopes
        manager = HarnessProcesses.instance()
        node_directory = os.path.dirname(config_path)
        directory = node_directory
        if ctx.get("session_id") not in (None, "default"):
            directory = os.path.dirname(ctx["messages_path"])
        branch_prefix = build_branch_context_prompt(
            directory,
            exclude_message_id=str(input_message.get("id") or ""),
        )
        effective_text = f"{branch_prefix}\n\n{text}" if branch_prefix else text
        detached = False
        try:
            response = manager.execute(
                self.harness_id,
                HarnessContext(config_path, directory, {**ctx, "input_envelope": input_message}),
                effective_text,
            )
        except HarnessDetachRequested:
            detached = True
            raise
        finally:
            if (
                not detached
                and directory != node_directory
                and (
                    self.harness_id != "acp_agent"
                    or bool(ctx.get("group_chat_id"))
                    or ctx.get("source") in GROUP_TASK_SOURCES
                )
            ):
                manager.forget(directory)
        if branch_prefix:
            clear_branch_context_seed(directory)
        output_parts = response.metadata.get("output_parts")
        if isinstance(output_parts, list) and output_parts:
            parts = [*([{"type": "text", "text": response.text}] if response.text else []), *output_parts]
            output = normalize_envelope({"role": "assistant", "parts": parts}, default_role="assistant")
        else:
            output = build_text_envelope(response.text, role="assistant")
        output = append_channel_meta(output, extract_channel_meta(input_message))
        if response.metadata.get("assistant_message_id"):
            output["id"] = response.metadata["assistant_message_id"]
        result = {"display": envelope_text(output), "display_message": output,
                  "routes": [{"output_index": 0, "payload": output}]}
        metadata = build_response_metadata_message(response.metadata, scope="final_assistant",
                                                  target_message_id=output.get("id"), fields=("response_metadata",))
        if metadata is not None:
            result["memory_sidecars"] = [metadata]
        return result
