"""ACP v1 live input: steer via _session/steering when advertised, else cancel and reprompt."""
from __future__ import annotations

from collections.abc import Callable
import inspect
import itertools
import logging
from pathlib import Path
import threading
import time

from src.harness.contracts import HarnessDetachRequested, HarnessTurnError
from src.message_protocol import envelope_text
from src.runtime_cancellation import raise_if_cancel_requested
from .acp_content import build_acp_prompt_blocks
from .acp_events import AcpEvents
from .acp_protocol import ACP_PROTOCOL_V1
from .acp_tool_cancellation import (
    AcpToolCancelHandle,
    AcpToolCancellationRegistry,
    dispatch_tool_cancellations,
)
from .user_inputs import take_user_inputs

logger = logging.getLogger(__name__)
ACP_STEERING_METHOD = "_session/steering"
ACP_TOOL_CALL_CANCEL_METHOD = "tool_call/cancel"
ANTIGRAVITY_NOT_FOUND_WARNING = "⚠ NOT_FOUND (code 404): Requested entity was not found."
ANTIGRAVITY_CONTINUE_PROMPT = "Continue from where the previous response stopped. Use the existing results of completed tool calls and do not repeat those operations."
BROKER_CHECKPOINT_EVENT_INTERVAL = 256
BROKER_CHECKPOINT_TIME_INTERVAL = 2.0


class _AcpTurnSteerHandle:
    """Single-turn steering handle preventing late or cross-continuation steer leakage."""

    def __init__(self, session_id: str, turn_epoch: int) -> None:
        self.session_id = session_id
        self.turn_epoch = turn_epoch
        self._lock = threading.Lock()
        self._expired = False

    @property
    def expired(self) -> bool:
        with self._lock:
            return self._expired

    def expire(self) -> None:
        with self._lock:
            self._expired = True


def _take_pending_inputs(request) -> list[tuple[str, dict | None]]:
    consume_envelopes = getattr(request, "consume_user_envelopes", None)
    if callable(consume_envelopes):
        envelopes = consume_envelopes()
        if not isinstance(envelopes, list) or any(not isinstance(item, dict) for item in envelopes):
            raise TypeError("Harness live envelope consumer must return a list of message dicts.")
        items: list[tuple[str, dict | None]] = []
        for item in envelopes:
            text = envelope_text(item).strip()
            if not text:
                raise TypeError("Harness live envelope consumer must return non-empty messages.")
            items.append((text, item))
        return items
    return [(text, None) for text in take_user_inputs(getattr(request, "consume_user_inputs", None))]


def _combine_pending(pending: list[tuple[str, dict | None]]) -> tuple[str, dict | None]:
    prompt = "\n\n".join(text for text, _ in pending)
    resource_parts: list[dict] = []
    for _, env in pending:
        if isinstance(env, dict) and isinstance(env.get("parts"), list):
            for part in env["parts"]:
                if isinstance(part, dict) and part.get("type") == "resource":
                    resource_parts.append(part)
    combined_envelope = {"role": "user", "parts": resource_parts} if resource_parts else None
    return prompt, combined_envelope


def run_acp_turn(
    client, session_id, text, request, events, *, on_permission=None, on_question=None,
    pending_tools: dict[str, dict] | None = None, on_pending_tools_update: Callable[[dict[str, dict]], None] | None = None,
    prompt_capabilities: dict | None = None, artifacts_dir: Path | None = None,
    on_state_update: Callable[[str, dict], None] | None = None, host=None, steering_supported: bool = False,
    target_id: str | None = None, tool_calls: dict[str, dict] | None = None, resumed_tools: dict[str, dict] | None = None,
    on_commit_broker_state: Callable[[], None] | None = None, on_checkpoint_broker_state: Callable[[], None] | None = None,
    protocol_version: int | None = None, config_path: str | None = None,
    tool_call_cancel_supported: bool | None = None, tool_call_cancel_reason_supported: bool | None = None,
):
    resolved_protocol_version = int(
        protocol_version if protocol_version is not None else getattr(client, "protocol_version", ACP_PROTOCOL_V1)
    )
    resolved_tool_call_cancel_supported = bool(
        tool_call_cancel_supported
        if tool_call_cancel_supported is not None
        else (getattr(client, "tool_call_cancel_supported", False) or resolved_protocol_version >= 2)
    )
    resolved_tool_call_cancel_reason_supported = bool(
        tool_call_cancel_reason_supported
        if tool_call_cancel_reason_supported is not None
        else getattr(client, "tool_call_cancel_reason_supported", False)
    )
    resolved_config_path = str(config_path or getattr(request, "config_path", "") or "").strip()
    prompt = f"{request.instruction}\n\n{text}" if request.instruction else text
    current_envelope = getattr(request, "input_envelope", None)
    active_pending_tools: dict[str, dict] = dict(pending_tools or {})
    shared_tool_calls: dict[str, dict] = tool_calls if tool_calls is not None else {}
    shared_resumed_tools: dict[str, dict] = resumed_tools if resumed_tools is not None else {}
    continued_after_not_found = False
    turn_epochs = itertools.count(1)
    has_live_inputs = callable(getattr(request, "consume_user_envelopes", None)) or getattr(request, "consume_user_inputs", None) is not None

    def _publish_pending(tools: dict[str, dict]) -> None:
        nonlocal active_pending_tools
        active_pending_tools = dict(tools)
        if on_pending_tools_update is not None:
            on_pending_tools_update(dict(active_pending_tools))

    def _commit_broker_progress() -> None:
        if on_commit_broker_state is not None:
            on_commit_broker_state()
            return
        commit = getattr(client, "commit_broker_progress", None)
        if callable(commit):
            commit()

    def _checkpoint_broker_progress() -> None:
        if on_checkpoint_broker_state is not None:
            on_checkpoint_broker_state()
            return
        _commit_broker_progress()

    while True:
        v2_prompt_accepted = False
        v2_seen_activity = False
        v2_idle_update: dict | None = None
        steer_handle = _AcpTurnSteerHandle(session_id, next(turn_epochs))

        def _on_turn_state_update(update: dict) -> None:
            nonlocal v2_seen_activity, v2_idle_update
            state = update.get("state")
            if state in {"running", "requires_action"}:
                v2_seen_activity = True
                v2_idle_update = None
            elif state == "idle":
                if v2_seen_activity or v2_prompt_accepted or update.get("stopReason") is not None:
                    v2_idle_update = dict(update)
                    steer_handle.expire()

        parser = AcpEvents(
            events,
            artifacts_dir=artifacts_dir,
            on_state_update=on_state_update,
            on_turn_state_update=_on_turn_state_update if resolved_protocol_version >= 2 else None,
            pending_tools=active_pending_tools,
            tool_calls=shared_tool_calls,
            resumed_tools=shared_resumed_tools,
            protocol_version=resolved_protocol_version,
        )
        parser.bind(session_id)
        client.on_update = parser.handle
        pending: list[tuple[str, dict | None]] = []
        cancelling = False
        steer_queue: list[tuple[str, dict | None]] = []
        inflight_steer: list[tuple[str, dict | None]] | None = None
        stopped_tool_reasons: dict[str, str] = {}
        cancel_handle = AcpToolCancelHandle.create(
            protocol_version=resolved_protocol_version,
            session_id=session_id,
            tool_call_cancel_supported=resolved_tool_call_cancel_supported,
            is_tool_active=parser.is_tool_active,
            is_tool_cancellable=parser.is_tool_cancellable,
        )
        if resolved_config_path:
            AcpToolCancellationRegistry.instance().register(resolved_config_path, cancel_handle)

        def _handle_tool_interrupt_reason(interrupt_text: str) -> None:
            nonlocal cancelling
            item = (interrupt_text, None)
            if steering_supported:
                (pending if steer_handle.expired else steer_queue).append(item)
                _dispatch_steering()
                return
            pending.append(item)
            if not cancelling:
                steer_handle.expire()
                client.notify("session/cancel", {"sessionId": session_id})
                cancelling = True

        def _dispatch_tool_cancellations() -> None:
            dispatch_tool_cancellations(
                cancel_handle=cancel_handle,
                client=client,
                parser=parser,
                session_id=session_id,
                method=ACP_TOOL_CALL_CANCEL_METHOD,
                reason_supported=resolved_tool_call_cancel_reason_supported,
                stopped_tool_reasons=stopped_tool_reasons,
                on_interrupt_reason=_handle_tool_interrupt_reason,
                logger=logger,
            )

        def _dispatch_steering() -> None:
            nonlocal inflight_steer
            if steer_handle.expired or cancelling or inflight_steer is not None or not steer_queue:
                return
            if not getattr(client, "primary_request_active", True):
                return
            bound_handle = steer_handle
            batch = list(steer_queue)
            steer_queue.clear()
            steer_text, steer_envelope = _combine_pending(batch)
            steer_blocks = build_acp_prompt_blocks(
                steer_text, steer_envelope, prompt_capabilities=prompt_capabilities,
            )
            inflight_steer = batch

            def on_steer_response(steer_result: dict) -> None:
                nonlocal inflight_steer
                sent = inflight_steer or []
                inflight_steer = None
                outcome = steer_result.get("outcome")
                if outcome == "injected":
                    if not bound_handle.expired:
                        _dispatch_steering()
                    return
                if outcome == "promptRequired":
                    bound_handle.expire()
                    pending.extend(sent)
                    if steer_queue:
                        pending.extend(steer_queue)
                        steer_queue.clear()
                    return
                raise RuntimeError(f"Unsupported ACP steering outcome: {steer_result!r}")

            client.start_side_request(
                ACP_STEERING_METHOD,
                {"sessionId": session_id, "prompt": steer_blocks, "_meta": {"steering": {"idleBehavior": "promptRequired"}}},
                on_steer_response,
            )

        def poll() -> bool:
            nonlocal cancelling
            detach_source = getattr(client, "detach_source", None)
            if detach_source is not None and detach_source.is_set():
                raise HarnessDetachRequested("Control-plane detach requested during ACP turn.")
            _dispatch_tool_cancellations()
            if not has_live_inputs:
                return cancelling
            incoming = _take_pending_inputs(request)
            if steering_supported:
                if incoming:
                    (pending if steer_handle.expired else steer_queue).extend(incoming)
                _dispatch_steering()
                return False
            pending.extend(incoming)
            if pending and not cancelling:
                steer_handle.expire()
                client.notify("session/cancel", {"sessionId": session_id})
                cancelling = True
            return cancelling

        prompt_blocks = build_acp_prompt_blocks(prompt, current_envelope, prompt_capabilities=prompt_capabilities)
        params = {"sessionId": session_id, "prompt": prompt_blocks}
        need_poll = has_live_inputs or resolved_protocol_version >= 2 or resolved_tool_call_cancel_supported
        options = {"on_poll": poll} if need_poll else {}
        if getattr(client, "is_broker_backed", False):
            last_checkpoint_at = time.monotonic()

            def _maybe_checkpoint() -> None:
                nonlocal last_checkpoint_at
                unacked = int(getattr(client, "applied_seq", 0) or 0) - int(getattr(client, "broker_acked_seq", 0) or 0)
                now = time.monotonic()
                if unacked <= 0 or (unacked < BROKER_CHECKPOINT_EVENT_INTERVAL and (now - last_checkpoint_at) < BROKER_CHECKPOINT_TIME_INTERVAL):
                    return
                _publish_pending(parser.all_active_tools())
                _checkpoint_broker_progress()
                last_checkpoint_at = now

            options["on_checkpoint"] = _maybe_checkpoint
        if on_permission is not None:
            try:
                params_list = list(inspect.signature(on_permission).parameters.values())
                supports_options = len(params_list) >= 3 or any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params_list)
            except (TypeError, ValueError):
                supports_options = False

            def _decide(call, offered=None):
                if cancelling:
                    return None
                return on_permission(call, poll, offered) if supports_options else on_permission(call, poll)

            options['on_permission'] = _decide
        if host is not None and has_live_inputs:
            host.on_poll = poll
        try:
            prompt_result = client.request("session/prompt", params, **options)
            if resolved_protocol_version >= 2 and "stopReason" not in prompt_result:
                v2_prompt_accepted = True
                if v2_idle_update is None:
                    client.drive_until(session_id, lambda: v2_idle_update is not None, **options)
                raw_stop = v2_idle_update.get("stopReason") if isinstance(v2_idle_update, dict) else None
                stop_reason = raw_stop if isinstance(raw_stop, str) and raw_stop else "end_turn"
                result = {"stopReason": stop_reason}
                if isinstance(v2_idle_update, dict) and isinstance(v2_idle_update.get("error"), dict):
                    result["error"] = v2_idle_update["error"]
            else:
                result = prompt_result
        except HarnessDetachRequested:
            _publish_pending(parser.all_active_tools())
            _commit_broker_progress()
            raise
        finally:
            steer_handle.expire()
            if resolved_config_path:
                AcpToolCancellationRegistry.instance().unregister(resolved_config_path, cancel_handle)
            if host is not None:
                host.on_poll = None
        # A natural end can beat cancellation or steering on the wire; both are
        # terminal acknowledgements. Other stop reasons remain real failures.
        if steer_queue:
            pending.extend(steer_queue)
            steer_queue.clear()
        pending.extend(_take_pending_inputs(request))
        # agy reports this provider failure as a plain assistant chunk followed by end_turn.
        if (target_id == "antigravity" and result.get("stopReason") == "end_turn"
                and not parser.reply_parts and parser.reply_text.strip() == ANTIGRAVITY_NOT_FOUND_WARNING):
            parser.record_usage(result)
            raise_if_cancel_requested(getattr(request, "cancel_source", None))
            if parser.has_unfinished_tools():
                raise RuntimeError("Antigravity HTTP 404 occurred with unfinished tool calls. Review their state before continuing.")
            if pending:
                _publish_pending(parser.settle_background_tools())
                _commit_broker_progress()
                prompt, current_envelope = _combine_pending(pending)
            elif continued_after_not_found:
                _publish_pending(parser.settle_background_tools())
                _commit_broker_progress()
                raise HarnessTurnError("Antigravity HTTP 404 persisted after one continuation on the same session.")
            elif not parser.completed_tool_in_prompt:
                _publish_pending(parser.settle_background_tools())
                _commit_broker_progress()
                raise HarnessTurnError(f"Antigravity provider error: {ANTIGRAVITY_NOT_FOUND_WARNING.removeprefix('⚠ ')}")
            else:
                _publish_pending(parser.settle_background_tools())
                _commit_broker_progress()
                continued_after_not_found = True
                prompt, current_envelope = ANTIGRAVITY_CONTINUE_PROMPT, None
                events.emit({
                    "type": "runtime_notice", "source": "acp_runtime", "stage": "provider_continue",
                    "provider": events.provider_id, "message": "Continuing the Antigravity session after a provider HTTP 404.",
                })
            events.text_snapshot("")
            continue
        if not pending:
            if (
                result.get("stopReason") == "end_turn"
                and parser.has_pending_question_tools()
                and on_question is not None
            ):
                suspended = parser.settle_suspended_tools()
                _publish_pending(suspended)
                _commit_broker_progress()
                parser.record_usage(result)
                parser.commit_message()

                def question_interrupted():
                    detach_source = getattr(client, "detach_source", None)
                    if detach_source is not None and detach_source.is_set():
                        raise HarnessDetachRequested("Control-plane detach requested during user question.")
                    pending.extend(_take_pending_inputs(request))
                    return bool(pending)

                answer = on_question(suspended, question_interrupted, parser.reply_text)
                pending.extend(_take_pending_inputs(request))
                if pending:
                    prompt, current_envelope = _combine_pending(pending)
                    continue
                if isinstance(answer, str) and answer.strip():
                    prompt = answer.strip()
                    current_envelope = None
                    continue
            finished = parser.finish(result)
            _publish_pending(parser.suspended_tools)
            _commit_broker_progress()
            return finished
        if result.get("stopReason") not in {"cancelled", "end_turn"}:
            raise RuntimeError(f"ACP turn ended before live input: {result.get('stopReason')}")
        if result["stopReason"] == "end_turn":
            suspended = parser.settle_suspended_tools()
            parser.record_usage(result)
            parser.commit_message()
            _publish_pending(suspended)
            _commit_broker_progress()
        else:
            parser.record_usage(result)
            parser.commit_progress()
            events.reset_stream()
            for call_id in list(events.started):
                stop_reason = stopped_tool_reasons.get(call_id)
                events.tool(
                    call_id=call_id, name=events.tools[call_id]["name"], phase="completed",
                    value=(f"Stopped by user: {stop_reason}" if stop_reason else "Cancelled to apply additional user input."),
                    error=True,
                )
            _publish_pending(parser.preserved_background_tools())
            _commit_broker_progress()
        prompt, current_envelope = _combine_pending(pending)
