from __future__ import annotations

import json
from typing import Any

from src.providers.mid_turn_user_inputs import append_mid_turn_user_messages
from src.providers.openai_chat_transport import OpenAIChatTransport
from src.providers.provider_message_policy import ProviderMessagePolicy
from src.providers.tool_call_execution import execute_tool_call_items_parallel
from src.providers.tool_call_execution import parse_openai_tool_call_items
from src.providers.tool_turn_protocol import prepare_chat_completions_messages
from src.providers.tool_image_input import append_chat_tool_images
from src.service_host import HostBoundService
from src.tool.tool_call_protocol import to_openai_tool_call


class OpenAIChatRuntime(OpenAIChatTransport, HostBoundService):
    def _write_responses_http_debug(self, *, url, payload_json, status_code, response_body) -> None:
        _ = url, payload_json, status_code, response_body
        return None

    def _chat_completions_url(self) -> str:
        base_url = str(self.config["baseUrl"]).rstrip("/")
        if base_url.endswith("/chat/completions"):
            return base_url
        return f"{base_url}/chat/completions"

    def _chat_headers(self) -> dict[str, str]:
        auth_mode = str(self.config.get("authMode") or "api_key").strip().lower()
        if auth_mode != "api_key":
            from src.provider_auth_contracts import resolve_provider_request_credentials

            credentials = resolve_provider_request_credentials(self.config)
            return {
                "Content-Type": "application/json",
                **credentials.headers,
            }
        return {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.config['apiKey']}",
        }

    def _build_chat_payload(
        self,
        *,
        messages: list[dict[str, Any]],
        active_tools: list[dict[str, Any]] | None,
        reasoning_effort: object,
        thinking_mode: object,
        stream: bool,
    ) -> dict[str, Any]:
        from src.providers.tool_turn_protocol import repair_tool_turn_history
        from src.providers.write_payload_elision import elide_superseded_write_payloads
        from src.runtime_context.tool_task_context import refresh_tool_task_messages
        refreshed_messages = refresh_tool_task_messages(self, messages, responses=False)
        normalized_messages = ProviderMessagePolicy(instruction_role="system").normalize_messages(refreshed_messages)
        repaired_messages = elide_superseded_write_payloads(repair_tool_turn_history(normalized_messages))
        payload: dict[str, Any] = {
            "model": self.config["model"],
            "messages": prepare_chat_completions_messages(repaired_messages),
        }
        if active_tools:
            from src.providers.tool_schema_transform import transform_schema_for_openai
            normalized_tools = []
            for tool in active_tools:
                if isinstance(tool, dict) and tool.get("type") == "function" and isinstance(tool.get("function"), dict):
                    fn = dict(tool["function"])
                    if isinstance(fn.get("parameters"), dict):
                        fn["parameters"] = transform_schema_for_openai(fn["parameters"], strict=bool(fn.get("strict")))
                    normalized_tools.append({**tool, "function": fn})
                else:
                    normalized_tools.append(tool)
            payload["tools"] = normalized_tools
            session_gate = getattr(self, "_session_context_compaction_active_now", None)
            if callable(session_gate) and session_gate():
                payload["tool_choice"] = "required"
        thinking_type = str(thinking_mode or "").strip()
        # When thinking is disabled, omit both thinking and reasoning_effort.
        # Some OpenAI-compatible gateways (e.g. hy3) keep reasoning on solely
        # because reasoning_effort is present, even if thinking.type=disabled.
        if thinking_type in {"enabled", "auto"}:
            payload["thinking"] = {"type": thinking_type}
            effort = str(reasoning_effort or "").strip()
            if effort:
                payload["reasoning_effort"] = effort
        if stream:
            payload["stream"] = True
            payload["stream_options"] = {"include_usage": True}
        return payload

    def _send_chat_completions(
        self,
        *,
        messages,
        active_tools,
        run_tools,
        reasoning_effort,
        thinking_mode,
        web_search_mode,
        stream,
        stream_handler,
        thinking_stream_handler=None,
    ):
        url = self._chat_completions_url()
        payload = self._build_chat_payload(
            messages=messages,
            active_tools=active_tools,
            reasoning_effort=reasoning_effort,
            thinking_mode=thinking_mode,
            stream=bool(stream),
        )
        request_summary = self._emit_provider_payload_request_summary(
            payload,
            request_api="chat_completions",
            stream=bool(stream),
        )
        if run_tools and self._prepare_session_context_compaction_if_needed(
            active_tools,
            observed_input_tokens=request_summary.get("approx_input_tokens")
            if isinstance(request_summary, dict)
            else None,
        ):
            return self.Send(
                run_tools=run_tools,
                mode="chat",
                web_search=web_search_mode,
                thinking=thinking_mode,
                reasoning_effort=reasoning_effort,
                stream=stream,
                stream_handler=stream_handler,
                thinking_stream_handler=thinking_stream_handler,
            )
        payload_json = json.dumps(payload, ensure_ascii=False)
        self._checkpoint_provider_request(
            request_api="chat_completions",
            request_summary=request_summary,
        )
        try:
            if stream:
                result = self._stream_chat_completions_with_retry(
                    endpoint="chat/completions",
                    url=url,
                    headers=self._chat_headers(),
                    payload_json=payload_json,
                    stream_handler=stream_handler if callable(stream_handler) else None,
                    thinking_stream_handler=thinking_stream_handler if callable(thinking_stream_handler) else None,
                )
            else:
                result = self._post_json_with_retry(
                    endpoint="chat/completions",
                    url=url,
                    headers=self._chat_headers(),
                    payload_json=payload_json,
                )
        except Exception as exc:
            self._record_provider_failure(exc)
            raise
        self._record_provider_response(result)
        self._emit_provider_request_completed(request_summary, result)
        return self._handle_chat_completions_result(
            result,
            run_tools=run_tools,
            reasoning_effort=reasoning_effort,
            thinking_mode=thinking_mode,
            web_search_mode=web_search_mode,
            stream=stream,
            stream_handler=stream_handler,
            thinking_stream_handler=thinking_stream_handler,
        )

    def _handle_chat_completions_result(
        self,
        result,
        *,
        run_tools,
        reasoning_effort,
        thinking_mode,
        web_search_mode,
        stream,
        stream_handler,
        thinking_stream_handler=None,
    ):
        message, selected_idx = self._pick_chat_response_message(result.get("choices") if isinstance(result, dict) else None, run_tools)
        if not isinstance(message, dict):
            self._close_current_agent_step(reason="invalid_provider_message")
            return f"Error: Invalid message format in choice[{selected_idx}]"
        tool_calls = self._extract_openai_chat_tool_calls(message)
        from src.providers.finish_reason_guard import evaluate_finish_reason, extract_choice_finish_reason
        finish_decision = evaluate_finish_reason(
            extract_choice_finish_reason(result, selected_idx),
            has_tool_calls=bool(tool_calls),
            content_text="" if message.get("content") is None else str(message.get("content")),
        )
        if finish_decision.suppress_tools:
            tool_calls = []
            self._last_stop_reason = finish_decision.stop_reason
            raw_content = "" if message.get("content") is None else str(message.get("content"))
            text = raw_content.strip() or finish_decision.fallback_text
            self.Message("assistant", text, **self._assistant_final_message_fields(message))
            self._close_current_agent_step(reason=finish_decision.stop_reason)
            return text
        if tool_calls:
            self.AssistantProgress(message.get("content") or "", tool_calls=tool_calls)
            self.Message(
                "assistant",
                None,
                persist=False,
                **self._assistant_tool_call_message_fields(message, tool_calls),
            )
            if not run_tools:
                self._close_current_agent_step(reason="function_call_returned")
                return {"type": "function_call", "function": tool_calls[0]["function"], "tool_calls": tool_calls}
            executions = execute_tool_call_items_parallel(
                tool_call_items=parse_openai_tool_call_items(tool_calls, provider="openai_chat"),
                execute_tool_call_envelopes=self._execute_tool_call_envelopes_parallel,
            )
            images = self._append_tool_execution_messages_then_warnings(executions)
            append_chat_tool_images(self, images)
            self._session_context_compaction_gate_completed(executions)
            self._tool_context_compaction_gate_completed(executions)
            self._notify_companion_about_failed_tool_executions(executions)
            self._run_tool_context_compaction_gate_if_needed(executions)
            append_mid_turn_user_messages(self)
            return self.Send(
                run_tools=run_tools,
                mode="chat",
                web_search=web_search_mode,
                thinking=thinking_mode,
                reasoning_effort=reasoning_effort,
                stream=stream,
                stream_handler=stream_handler,
                thinking_stream_handler=thinking_stream_handler,
            )

        if self._session_context_compaction_active_now():
            raise RuntimeError(
                "session context compaction required compact_session_context, but the model returned no tool call"
            )
        content = message.get("content")
        text = "" if content is None else str(content)
        if self._tool_context_compaction_gate_active_now() and not self._finish_tool_context_compaction_gate_with_response(
            content
        ):
            self._retry_tool_context_compaction_gate("the model returned an empty response")
            return self.Send(
                run_tools=run_tools,
                mode="chat",
                web_search=web_search_mode,
                thinking=thinking_mode,
                reasoning_effort=reasoning_effort,
                stream=stream,
                stream_handler=stream_handler,
                thinking_stream_handler=thinking_stream_handler,
            )
        self.Message("assistant", text, **self._assistant_final_message_fields(message))
        self._close_current_agent_step(reason="assistant_final")
        return text

    def _assistant_tool_call_message_fields(self, message: dict[str, Any], tool_calls: list[dict]) -> dict[str, Any]:
        _ = message
        return {"tool_calls": tool_calls}

    def _assistant_final_message_fields(self, message: dict[str, Any]) -> dict[str, Any]:
        _ = message
        return {}

    def _extract_openai_chat_tool_calls(self, message) -> list[dict]:
        raw_tool_calls = message.get("tool_calls") if isinstance(message, dict) else None
        valid = [to_openai_tool_call(call) for call in parse_openai_tool_call_items(raw_tool_calls, provider="openai_chat")]
        return [call for call in valid if call]

    def _pick_chat_response_message(self, choices, run_tools):
        if not isinstance(choices, list) or not choices:
            return None, None
        if run_tools:
            for idx, choice in enumerate(choices):
                msg = (choice or {}).get("message")
                if self._extract_openai_chat_tool_calls(msg):
                    return msg, idx
        return (choices[0] or {}).get("message"), 0
