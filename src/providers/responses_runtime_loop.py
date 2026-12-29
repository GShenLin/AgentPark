import json
from functools import partial
from typing import Any

from src.providers.agent_context_history import load_agent_context_history
from src.providers.agent_context_history import save_agent_context_history
from src.providers.agent_turn_context import load_agent_turn_context_reference
from src.providers.agent_turn_context import save_agent_turn_context_reference
from src.providers.mid_turn_model_switch import apply_pending_responses_round_switch
from src.providers.mid_turn_user_inputs import consume_mid_turn_user_messages
from src.providers.provider_message_policy import MESSAGE_KIND_FIELD, MID_TURN_USER_INPUT_KIND
from src.providers.responses_runtime_context import build_responses_agent_environment_context
from src.providers.responses_runtime_context import build_responses_turn_context
from src.providers.responses_runtime_context import runtime_context_history_items
from src.providers.responses_empty_message import EmptyMessageFeedbackController
from src.providers.responses_item_runtime import ResponsesItemLevelToolRunner
from src.providers.responses_tool_recovery import ResponsesToolRecovery
from src.providers.responses_stream_recovery import ResponsesToolsInterrupted
from src.providers.responses_runtime_request import build_and_emit_responses_request_payload
from src.providers.responses_runtime_mode import resolve_responses_runtime_mode
from src.providers.responses_runtime_protocol import ResponsesStreamText
from src.providers.responses_runtime_support import ResponsesStreamCallbacks
from src.providers.responses_runtime_support import ResponsesStructuredResultAccumulator
from src.providers.responses_runtime_support import abort_responses_item_tool_runner
from src.providers.responses_runtime_support import close_responses_item_tool_runner
from src.providers.responses_runtime_support import consume_responses_mid_turn_input_items
from src.providers.responses_runtime_support import emit_responses_turn_debug
from src.providers.responses_runtime_support import finish_responses_tools_batch
from src.providers.responses_batch_transient import (
    build_responses_tool_followup_transition,
    rebuild_responses_input_with_transient,
)
from src.providers.responses_runtime_outcomes import handle_empty_response, finish_response_turn
from src.runtime_cancellation import CancellationRequested
from src.tool.tool_call_protocol import to_openai_tool_call
from src.tool.dynamic_registry import consume_registered_tool_change

def send_via_responses(
    runtime,
    *,
    messages,
    active_tools,
    run_tools,
    regular_active_tools=None,
    web_search_mode="disabled",
    stream_handler=None,
    thinking_stream_handler=None,
    **provider_options,
):
    self = runtime
    url, headers = self._responses_request_target()
    if regular_active_tools is None:
        regular_active_tools = active_tools
    tools_payload = self._build_responses_tools(
        active_tools,
        web_search_mode,
    )
    current_input = self._build_responses_input(messages)
    explicit_context_input = list(current_input)
    stream_text = ResponsesStreamText()
    mode_decision = resolve_responses_runtime_mode(self)
    use_item_level_mode = mode_decision.mode == "item_level"
    use_stream, empty_message_feedback, request_index = (
        callable(stream_handler) or callable(thinking_stream_handler) or use_item_level_mode
        or self.config.get("authMode") == "chatgpt_plan",
        EmptyMessageFeedbackController(),
        0,
    )
    model_reference_context_item: dict[str, Any] | None = None
    persistent_reference_context_item = load_agent_turn_context_reference(self)
    context_history_items = runtime_context_history_items(load_agent_context_history(self))
    context_history_items_to_save, sticky_request_instructions = list(context_history_items), ""
    if callable(reset_loop_guard := getattr(self, "_reset_tool_call_loop_guard", None)):
        reset_loop_guard()
    last_request_summary: dict[str, Any] | None = None
    structured_result_accumulator = ResponsesStructuredResultAccumulator()
    self._last_responses_structured_result = {}
    thinking_text = ResponsesStreamText()
    stream_callbacks = ResponsesStreamCallbacks(
        runtime=self,
        stream_handler=stream_handler,
        thinking_stream_handler=thinking_stream_handler,
        stream_text=stream_text,
        thinking_text=thinking_text,
    )
    _emit_turn_debug = partial(emit_responses_turn_debug, self, mode_decision)

    tool_recovery, pending_batch_transient = ResponsesToolRecovery(), None
    while True:
        switched, web_search_mode = apply_pending_responses_round_switch(
            self, provider_options, web_search_mode=web_search_mode,
        )
        if switched:
            url, headers = self._responses_request_target()
            tools_payload = self._build_responses_tools(active_tools, web_search_mode)
        refreshed_tools, registry_changed = consume_registered_tool_change(self, regular_active_tools)
        if registry_changed:
            regular_active_tools = active_tools = refreshed_tools
            request_tools = regular_active_tools
            if self._session_context_compaction_active_now():
                request_tools = self._session_context_compaction_active_tools(request_tools)
            elif self._tool_context_compaction_gate_active_now():
                request_tools = self._tool_context_compaction_active_tools(request_tools)
            tools_payload = self._build_responses_tools(request_tools, web_search_mode)
        session_gate_started = run_tools and self._prepare_session_context_compaction_if_needed(
            regular_active_tools
        )
        if session_gate_started:
            tools_payload = self._build_responses_tools(
                self._session_context_compaction_active_tools(regular_active_tools),
                web_search_mode,
            )
            current_input = rebuild_responses_input_with_transient(self, pending_batch_transient)
            explicit_context_input = list(current_input)
        item_tool_runner = ResponsesItemLevelToolRunner(self, run_tools=run_tools) if use_item_level_mode else None

        _close_item_tool_runner = partial(close_responses_item_tool_runner, item_tool_runner)
        _abort_item_tool_runner = partial(abort_responses_item_tool_runner, item_tool_runner)

        stream_text.reset()
        thinking_text.reset()
        request_index += 1
        turn_context = build_responses_turn_context(
            self,
            current_input=current_input,
            tools_payload=tools_payload,
            mode_decision=mode_decision,
            request_index=request_index,
            model_reference_context_item=model_reference_context_item,
            persistent_reference_context_item=persistent_reference_context_item,
            environment_context_builder=build_responses_agent_environment_context,
        )
        context_item = turn_context.context_item
        context_update = turn_context.context_update
        model_reference_context_item = persistent_reference_context_item = context_item
        self._emit_responses_context_update(context_update)
        input_with_context_history = list(current_input)
        if (
            context_history_items
            and turn_context.persistent_update_mode == "unchanged"
            and not runtime_context_history_items(input_with_context_history)
        ):
            input_with_context_history = [*context_history_items, *input_with_context_history]
        request_input = self._with_agent_environment_context(
            input_with_context_history,
            context=turn_context.environment_context,
            project_instructions_context=turn_context.project_instructions_context,
            project_instructions_notice=turn_context.project_instructions_notice,
            turn_context_update=context_update,
            include_runtime_context=True,
        )
        request_input, request_instructions = self._prepare_responses_request_input(request_input)
        if request_instructions:
            sticky_request_instructions = request_instructions
        elif sticky_request_instructions:
            request_instructions = sticky_request_instructions
        if request_index == 1:
            explicit_context_input = list(request_input)
        context_history_items_to_save = runtime_context_history_items(request_input)
        request_payload = build_and_emit_responses_request_payload(
            self,
            request_index=request_index,
            request_input=request_input,
            tools_payload=tools_payload,
            use_stream=use_stream,
            mode_decision=mode_decision,
            context_update=context_update,
            request_instructions=request_instructions,
            provider_options=provider_options,
        )
        payload_json = request_payload.payload_json
        last_request_summary = request_payload.request_summary
        request_input_item_count = request_payload.input_item_count
        if run_tools and self._prepare_session_context_compaction_if_needed(
            regular_active_tools,
            observed_input_tokens=last_request_summary.get("approx_input_tokens")
            if isinstance(last_request_summary, dict)
            else None,
        ):
            tools_payload = self._build_responses_tools(
                self._session_context_compaction_active_tools(regular_active_tools),
                web_search_mode,
            )
            current_input = rebuild_responses_input_with_transient(self, pending_batch_transient)
            explicit_context_input = list(current_input)
            _close_item_tool_runner()
            continue
        self._checkpoint_provider_request(
            request_api="responses",
            request_summary=last_request_summary,
        )
        pending_batch_transient = None
        recovered_tools = None
        try:
            result = self._send_responses_request(
                url=url,
                headers=headers,
                payload_json=payload_json,
                stream_handler=stream_callbacks.on_stream if use_stream else None,
                thinking_stream_handler=stream_callbacks.on_thinking if use_stream else None,
                item_event_handler=item_tool_runner,
            )
        except ResponsesToolsInterrupted as exc:
            recovered_tools = tool_recovery.recover(self, item_tool_runner, exc)
        except CancellationRequested as exc:
            _abort_item_tool_runner("cancelled", exc)
            self._record_provider_failure(exc)
            raise
        except RuntimeError as exc:
            _abort_item_tool_runner("stream_failed", exc)
            recovered = self._replace_recent_tool_result_with_submission_error(str(exc))
            self._record_provider_failure(exc, terminal=not recovered)
            if recovered:
                current_input = self._build_responses_input(self._get_messages_with_memory())
                explicit_context_input = list(current_input)
                continue
            raise
        except Exception as exc:
            _abort_item_tool_runner("stream_failed", exc)
            self._record_provider_failure(exc)
            raise

        if recovered_tools is not None:
            content, function_calls, response_id = "", recovered_tools.calls, recovered_tools.response_id
            structured_result = structured_result_accumulator.add({})
            turn_structured_result = {}
        else:
            self._record_provider_response(result)
            self._emit_provider_request_completed(last_request_summary, result)
            self._emit_responses_service_tier_result(result)
            content, function_calls, response_id = self._parse_responses_output_envelopes(result)
            if item_tool_runner is not None:
                function_calls = item_tool_runner.reconcile_completed_calls(function_calls)
            turn_structured_result = self._parse_responses_structured_result(result)
            structured_result = structured_result_accumulator.add(turn_structured_result)
            self._last_responses_structured_result = dict(structured_result)
            save_agent_turn_context_reference(self, context_item)
            save_agent_context_history(self, context_history_items_to_save)
            empty_message_action = empty_message_feedback.inspect(
                result=result,
                content=content,
                function_calls=function_calls,
                stream_text=stream_text.text,
                current_input=current_input,
                explicit_context_input=explicit_context_input,
                response_id=response_id,
                request_summary=last_request_summary,
            )
            if empty_message_action.kind != "none":
                outcome = handle_empty_response(
                    self, empty_message_action=empty_message_action, active_tools=active_tools,
                    tools_payload=tools_payload, web_search_mode=web_search_mode, response_id=response_id,
                    request_input_item_count=request_input_item_count, use_stream=use_stream,
                    emit_turn_debug=_emit_turn_debug,
                )
                _close_item_tool_runner()
                if outcome.finished:
                    return outcome.result
                current_input, tools_payload = outcome.current_input, outcome.tools_payload
                explicit_context_input = list(current_input)
                continue

        if function_calls:
            display_tool_calls = [to_openai_tool_call(call) for call in function_calls]
            if self._has_visible_text(content):
                self.AssistantProgress(content, tool_calls=display_tool_calls, **turn_structured_result)
            elif recovered_tools is None:
                self.ProviderTurnMetadata(tool_calls=display_tool_calls, **turn_structured_result)
            self.Message("assistant", None, persist=False, tool_calls=display_tool_calls)
            if not run_tools:
                _emit_turn_debug(
                    response_id=response_id,
                    content=content,
                    function_call_count=len(function_calls),
                    next_continuation_mode="function_call_returned",
                    request_input_item_count=request_input_item_count,
                    followup_item_count=0,
                    stream=use_stream,
                )
                _close_item_tool_runner()
                self._close_current_agent_step(reason="function_call_returned")
                return {
                    "type": "function_call",
                    "function": display_tool_calls[0]["function"],
                    "tool_calls": display_tool_calls,
                }

            continuation_items = (recovered_tools.continuation_items if recovered_tools is not None
                                  else self._responses_continuation_input_items(result, function_calls))
            executions, followup_items, batch_transient = finish_responses_tools_batch(
                self, item_tool_runner, function_calls, response_id=response_id,
                stream=use_stream, recovered=recovered_tools, headers=headers,
            )

            compaction_changed = bool(getattr(self, "_tool_context_compaction_changed", False))
            session_compaction_completed = self._session_context_compaction_gate_completed(executions)
            compaction_completed = self._tool_context_compaction_gate_completed(executions)
            self._notify_companion_about_failed_tool_executions(executions)
            refreshed_tools, registry_changed = consume_registered_tool_change(
                self, regular_active_tools
            )
            if registry_changed:
                regular_active_tools = refreshed_tools
                active_tools = refreshed_tools

            if session_compaction_completed:
                current_input = self._build_responses_input(self._get_messages_with_memory())
                explicit_context_input = list(current_input)
                tools_payload = self._build_responses_tools(regular_active_tools, web_search_mode)
                _emit_turn_debug(
                    response_id=response_id,
                    content=content,
                    function_call_count=len(function_calls),
                    next_continuation_mode="session_context_compaction",
                    request_input_item_count=request_input_item_count,
                    followup_item_count=len(followup_items),
                    stream=use_stream,
                )
                continue

            if compaction_completed and compaction_changed:
                mid_turn_user_messages = consume_mid_turn_user_messages(self)
                for message in mid_turn_user_messages:
                    self.Message("user", message.get("content"), persist=False, **{MESSAGE_KIND_FIELD: MID_TURN_USER_INPUT_KIND})
                current_input = self._build_responses_input(self._get_messages_with_memory())
                explicit_context_input = list(current_input)
                tools_payload = self._build_responses_tools(regular_active_tools, web_search_mode)
                _emit_turn_debug(
                    response_id=response_id,
                    content=content,
                    function_call_count=len(function_calls),
                    next_continuation_mode="tool_context_compaction",
                    request_input_item_count=request_input_item_count,
                    followup_item_count=len(followup_items),
                    stream=use_stream,
                )
                continue

            # Interrupted tools continue with explicit calls and outputs, even
            # if the stream failed before a response ID became available.
            missing_required_id = (
                recovered_tools is None and not response_id
                and self._responses_requires_response_id_for_tool_followup()
            )
            if not followup_items or missing_required_id:
                _emit_turn_debug(
                    response_id=response_id,
                    content=content,
                    function_call_count=len(function_calls),
                    next_continuation_mode="invalid_no_followup",
                    request_input_item_count=request_input_item_count,
                    followup_item_count=0,
                    stream=use_stream,
                )
                self._close_current_agent_step(reason="invalid_tool_continuation")
                return content or "Error: invalid function call continuation in Responses API."

            transition = build_responses_tool_followup_transition(
                self,
                executions=executions,
                continuation_items=continuation_items,
                followup_items=followup_items,
                recovered=recovered_tools,
                explicit_context_input=explicit_context_input,
                active_tools=active_tools,
                regular_active_tools=regular_active_tools,
                web_search_mode=web_search_mode,
                consume_mid_turn_input_items=consume_responses_mid_turn_input_items,
                batch_transient=batch_transient,
            )
            current_input = transition.current_input
            explicit_context_input = transition.explicit_context_input
            tools_payload = transition.tools_payload
            pending_batch_transient = transition.pending_batch_transient
            _emit_turn_debug(
                response_id=response_id,
                content=content,
                function_call_count=len(function_calls),
                next_continuation_mode=transition.continuation_mode,
                request_input_item_count=request_input_item_count,
                followup_item_count=len(followup_items),
                stream=use_stream,
            )
            continue

        outcome = finish_response_turn(
            self, content=content, stream_text=stream_text, active_tools=active_tools,
            web_search_mode=web_search_mode, request_input_item_count=request_input_item_count,
            use_stream=use_stream, structured_result=structured_result, result=result, response_id=response_id,
            emit_turn_debug=_emit_turn_debug,
        )
        _close_item_tool_runner()
        if outcome.finished:
            return outcome.result
        current_input, tools_payload = outcome.current_input, outcome.tools_payload
        explicit_context_input = list(current_input)
