import uuid

from src.base_agent import BaseAgent
from src.providers.openai_chat_runtime import OpenAIChatRuntime
from src.providers.openai_image_generation import OpenAIImageGeneration
from src.providers.openai_mapping import OpenAIResponsesMapping
from src.providers.openai_responses_runtime import OpenAIResponsesRuntime
from src.providers.openai_transport import OpenAITransport
from src.providers.tool_feedback import ToolFeedbackMixin
from src.providers.tool_call_runtime import ToolCallExecutionRuntime
from src.service_host import ServiceHost
from src.switch_utils import parse_switch_mode


class OpenAIAgent(ToolFeedbackMixin, ServiceHost, BaseAgent):
    def __init__(self, provider_id="openai", memory_file_path=None, system_prompt=None, internal_memory_enabled=True):
        super().__init__(
            provider_id,
            memory_file_path=memory_file_path,
            system_prompt=system_prompt,
            internal_memory_enabled=internal_memory_enabled,
        )
        # Match Codex's session-scoped Responses cache contract. The value is
        # stable for this agent conversation and distinct across agent instances.
        self._responses_prompt_cache_key = str(uuid.uuid4())
        self.config = self._read_provider_config_from_file()
        self._responses_turn_state = ""
        self.system_prompt = system_prompt
        self._service_targets_cache = None

    def _create_chat_runtime(self):
        return OpenAIChatRuntime(self)

    def _create_responses_runtime(self):
        return OpenAIResponsesRuntime(self)

    def _create_tool_call_runtime(self):
        return ToolCallExecutionRuntime(self)

    def _build_chat_active_tools(self, active_tools, *, web_search_mode: str):
        _ = web_search_mode
        return active_tools

    def _iter_service_targets(self) -> tuple[object, ...]:
        try:
            cached = object.__getattribute__(self, "_service_targets_cache")
        except AttributeError:
            cached = None
        if cached is None:
            cached = (
                OpenAITransport(self),
                self._create_chat_runtime(),
                OpenAIResponsesMapping(self),
                self._create_tool_call_runtime(),
                self._create_responses_runtime(),
            )
            object.__setattr__(self, "_service_targets_cache", cached)
        return cached

    def Send(
        self,
        tools=None,
        run_tools=True,
        mode="chat",
        web_search=None,
        thinking=None,
        reasoning_effort=None,
        reasoning_summary=None,
        stream=False,
        stream_handler=None,
        thinking_stream_handler=None,
        mode_options=None,
    ):
        self.config = self._read_provider_config_from_file()
        self._responses_turn_state = ""
        if str(mode).strip().lower() == "image_generation":
            return OpenAIImageGeneration(self).send(mode_options)
        if str(mode or "chat").strip().lower() != "chat":
            raise ValueError("OpenAI agent supports chat and image_generation modes.")

        self._inject_unknown_tool_outcomes()
        effort_source = reasoning_effort
        if effort_source is None or effort_source == "":
            effort_source = self.config.get("reasoningEffort", "")
        summary_source = reasoning_summary
        if summary_source is None or summary_source == "":
            summary_source = self.config.get("reasoningSummary", "")
        regular_active_tools = tools if tools else list(self.tool_declarations or [])
        if run_tools:
            self._prepare_session_context_compaction_if_needed(regular_active_tools)
        active_tools = self._session_context_compaction_active_tools(regular_active_tools)
        active_tools = self._tool_context_compaction_active_tools(active_tools)
        messages = self._get_messages_with_memory()
        messages = self._ensure_runtime_instruction(messages, self.system_prompt)
        web_search_mode = self._effective_feature_switch(
            "web_search",
            parse_switch_mode(web_search, default="disabled"),
            supported_default=self._supports_responses_api(),
        )
        thinking_source = thinking
        if thinking_source is None or thinking_source == "":
            thinking_source = self.config.get("thinking", "")
        thinking_mode = self._effective_feature_switch(
            "thinking",
            parse_switch_mode(thinking_source, default="disabled"),
            supported_default=not self._supports_responses_api(),
        )
        if (
            self._supports_responses_api()
            and (thinking is None or thinking == "")
            and str(effort_source or "").strip()
        ):
            thinking_mode = "enabled"
        if not self._supports_responses_api():
            chat_active_tools = self._build_chat_active_tools(
                active_tools,
                web_search_mode=web_search_mode,
            )
            return self._send_chat_completions(
                messages=messages,
                active_tools=chat_active_tools,
                run_tools=run_tools,
                reasoning_effort=effort_source,
                thinking_mode=thinking_mode,
                web_search_mode=web_search_mode,
                stream=stream,
                stream_handler=stream_handler,
                thinking_stream_handler=thinking_stream_handler if stream and callable(thinking_stream_handler) else None,
            )
        return self._send_via_responses(
            messages=messages,
            active_tools=active_tools,
            regular_active_tools=regular_active_tools,
            run_tools=run_tools,
            thinking_mode=thinking_mode,
            reasoning_effort=effort_source,
            reasoning_summary=summary_source,
            web_search_mode=web_search_mode,
            stream_handler=stream_handler if stream and callable(stream_handler) else None,
            thinking_stream_handler=thinking_stream_handler if stream and callable(thinking_stream_handler) else None,
        )

    def _effective_feature_switch(self, feature_name: str, requested_mode: str | None, *, supported_default: bool) -> str:
        mode = requested_mode if requested_mode in {"enabled", "disabled", "auto"} else "disabled"
        if mode == "disabled":
            return "disabled"
        features = self.config.get("features") if isinstance(self.config, dict) else None
        feature = features.get(feature_name) if isinstance(features, dict) else None
        supported = bool(feature.get("supported")) if isinstance(feature, dict) else bool(supported_default)
        return mode if supported else "disabled"
