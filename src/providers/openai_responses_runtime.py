import json

from src.providers.provider_runtime_events import emit_provider_runtime_notice
from src.providers.responses_runtime import ResponsesRuntime


class OpenAIResponsesRuntime(ResponsesRuntime):
    _REASONING_SUMMARY_VALUES = {"auto", "concise", "detailed", "disabled"}
    _REQUEST_SERVICE_TIERS = {"fast": "priority", "ultrafast": "ultrafast"}

    def _requested_service_tier(self) -> str | None:
        return self._REQUEST_SERVICE_TIERS.get(self.config.get("serviceTier"))

    def _apply_responses_session_headers(self, headers: dict[str, str]) -> None:
        prompt_cache_key = str(
            getattr(self, "_responses_prompt_cache_key", "") or ""
        ).strip()
        if prompt_cache_key:
            headers["session-id"] = prompt_cache_key
            headers["thread-id"] = prompt_cache_key
            headers["x-client-request-id"] = prompt_cache_key
        turn_state = str(getattr(self, "_responses_turn_state", "") or "").strip()
        if turn_state:
            headers["x-codex-turn-state"] = turn_state
        else:
            headers.pop("x-codex-turn-state", None)

    def _record_responses_response_headers(self, headers: dict[str, str] | None) -> None:
        if not isinstance(headers, dict):
            return
        turn_state = str(
            headers.get("x-codex-turn-state") or headers.get("X-Codex-Turn-State") or ""
        ).strip()
        if turn_state and not str(getattr(self, "_responses_turn_state", "") or "").strip():
            setattr(self.host, "_responses_turn_state", turn_state)

    def _responses_payload_extra(self, **provider_options):
        payload = {}
        prompt_cache_key = str(
            getattr(self, "_responses_prompt_cache_key", "") or ""
        ).strip()
        if prompt_cache_key:
            payload["prompt_cache_key"] = prompt_cache_key
        if str(self.config.get("authMode") or "api_key").strip().lower() in {"codex", "chatgpt_plan"}:
            payload["store"] = False
        service_tier = self._requested_service_tier()
        if service_tier:
            payload["service_tier"] = service_tier

        thinking_mode = str(provider_options.get("thinking_mode") or "").strip().lower()
        reasoning_effort = str(provider_options.get("reasoning_effort") or "").strip()
        # Responses models use reasoning.effort as the authoritative reasoning
        # control. The generic `thinking` switch is retained for providers whose
        # APIs expose a separate thinking toggle, but it must not silently erase
        # an explicit Responses reasoning effort.
        if not reasoning_effort and thinking_mode == "disabled":
            reasoning_effort = "none"
        if reasoning_effort:
            reasoning = {"effort": reasoning_effort}
            reasoning_summary = self._resolve_reasoning_summary(provider_options.get("reasoning_summary"))
            if reasoning_effort != "none" and reasoning_summary != "disabled":
                reasoning["summary"] = reasoning_summary
            payload["reasoning"] = reasoning
            if reasoning_effort != "none":
                payload["include"] = ["reasoning.encrypted_content"]
        return payload

    def _responses_required_includes(self, tools_payload) -> list[str]:
        tool_types = {
            str(item.get("type") or "").strip().lower()
            for item in (tools_payload if isinstance(tools_payload, list) else [])
            if isinstance(item, dict)
        }
        if tool_types & {"web_search", "web_search_preview"}:
            return ["web_search_call.action.sources"]
        return []

    def _resolve_reasoning_summary(self, value):
        summary = str(value or "").strip().lower()
        if not summary:
            summary = str(self.config.get("reasoningSummary") or "").strip().lower()
        if not summary:
            summary = "auto"
        if summary not in self._REASONING_SUMMARY_VALUES:
            raise ValueError("OpenAI Responses reasoning_summary must be auto, concise, detailed, or disabled.")
        return summary

    def _emit_responses_service_tier_result(self, result) -> None:
        requested = self._requested_service_tier()
        if not requested:
            return
        actual = str(result.get("service_tier") or "").strip().lower() if isinstance(result, dict) else ""
        if actual == requested or (requested == "priority" and actual == "fast"):
            outcome = "confirmed"
        elif actual:
            outcome = "fallback"
        else:
            outcome = "unreported"
        self._emit_responses_runtime_notice(
            stage="openai_responses_service_tier",
            payload={
                "requested_service_tier": requested,
                "actual_service_tier": actual,
                "outcome": outcome,
            },
        )

    def _responses_continuation_input_items(self, result, function_calls):
        return self._build_responses_continuation_input_items(result, function_calls)

    def _validate_responses_followup_call_id(self, call_id: str) -> None:
        if call_id.startswith("fc_"):
            raise ValueError(
                "OpenAI Responses function_call_output.call_id cannot use an output item id. "
                "Expected the call_id from the function_call item."
            )

    def _emit_responses_item_level_abort(self, summary):
        payload = dict(summary) if isinstance(summary, dict) else {"reason": "aborted"}
        payload["responses_mode"] = "item_level"
        self._emit_responses_runtime_notice(stage="openai_responses_item_level_abort", payload=payload)

    def _emit_responses_turn_debug(
        self,
        *,
        response_id,
        content,
        function_call_count,
        next_continuation_mode,
        request_input_item_count,
        followup_item_count,
        stream,
        responses_mode="whole_response",
        requested_responses_mode="whole_response",
        responses_mode_fallback_reason="",
    ) -> None:
        payload = {
            "responses_mode": str(responses_mode or "").strip(),
            "requested_responses_mode": str(requested_responses_mode or "").strip(),
            "responses_mode_fallback_reason": str(responses_mode_fallback_reason or "").strip(),
            "response_id_present": bool(str(response_id or "").strip()),
            "response_id": str(response_id or "").strip(),
            "function_call_count": int(function_call_count or 0),
            "content_chars": len(str(content or "")),
            "content_preview": self._preview_responses_debug_text(content),
            "next_continuation_mode": str(next_continuation_mode or "").strip(),
            "request_input_item_count": int(request_input_item_count or 0),
            "followup_item_count": int(followup_item_count or 0),
            "stream": bool(stream),
        }
        self._emit_responses_runtime_notice(stage="openai_responses_turn", payload=payload)

    def _emit_responses_runtime_notice(self, *, stage, payload):
        emit_provider_runtime_notice(
            getattr(self, "tool_event_callback", None),
            provider=getattr(self, "provider_name", "openai"),
            message=json.dumps(payload, ensure_ascii=False, sort_keys=True),
            stage=stage,
        )

    @staticmethod
    def _preview_responses_debug_text(text, limit=160):
        normalized = " ".join(str(text or "").split())
        if len(normalized) <= limit:
            return normalized
        return normalized[: limit - 3] + "..."
