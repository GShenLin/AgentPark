"""Streamlined vision client using Responses WebSocket / CurlHttpTransport / Chat Completions."""
from __future__ import annotations

import json
from typing import Any, Callable

from pydantic import ValidationError

from src.config_loader import ConfigLoader
from src.provider_auth_contracts import resolve_provider_request_credentials
from src.providers.curl_transport import CurlHttpTransport
from src.providers.provider_errors import ProviderConfigError
from src.providers.responses_websocket_handshake import ResponsesWebSocketUnavailable
from src.runtime_cancellation import raise_if_cancel_requested, sleep_with_cancel
from .contracts import ActorMode, FastActorConfig, FastActorDecision, GoalCheckResult, LiveDecision
from .review import TEMPORAL_REVIEW_INSTRUCTIONS, TemporalReviewResult, check_frame_ids, temporal_review_tool_schema
from .vision_chat_compat import (
    chat_completions_thinking_disabled,
    request_chat_completions_function,
    uses_chat_completions_api,
)
from .vision_response import VisualPreflightError, VisualResponseError
from .vision_responses_http import build_responses_payload, execute_responses_http
from .vision_schemas import (
    DESKTOP_BACKGROUND_INSTRUCTIONS,
    DESKTOP_DRIVE_INSTRUCTIONS,
    DESKTOP_GUIDE_INSTRUCTIONS,
    LIVE_GAME_INSTRUCTIONS,
    VERIFY_GOAL_INSTRUCTIONS,
    desktop_tool_schema,
    live_tool_schema,
    verify_goal_tool_schema,
)
from .vision_ws import ResponsesWebSocketSession


class OpenAIResponsesFastVisionClient:
    """Unified fast visual client supporting Responses WS, Responses SSE, and Chat Completions."""

    def __init__(self, config: FastActorConfig, *, provider_config: dict[str, Any] | None = None) -> None:
        self.config = config
        self._provider_config = provider_config
        self._transport = CurlHttpTransport()
        self._transport.provider_id = self.config.provider_id
        self._ws_session: ResponsesWebSocketSession | None = None
        self.last_call_metrics: dict[str, Any] | None = None

    def close(self) -> None:
        session, self._ws_session = self._ws_session, None
        if session is not None:
            session.close(suppress_raise=True)

    def _load_provider_config(self) -> dict[str, Any]:
        if self._provider_config is not None:
            return self._provider_config
        cfg = ConfigLoader().get_provider_config(self.config.provider_id)
        if not isinstance(cfg, dict):
            raise VisualPreflightError(f"Provider '{self.config.provider_id}' is unavailable.")
        return cfg

    def _resolve_endpoint(self) -> tuple[dict[str, Any], str, dict[str, str], Any]:
        provider_cfg = self._load_provider_config()
        try:
            resolved = resolve_provider_request_credentials(provider_cfg)
        except (ProviderConfigError, ValueError) as exc:
            raise VisualPreflightError(str(exc)) from exc
        base_url = str(resolved.base_url or provider_cfg.get('baseUrl') or 'https://api.openai.com/v1').rstrip('/')
        headers = {'Content-Type': 'application/json', **dict(resolved.headers or {})}
        secrets = [
            v for k, v in (resolved.headers or {}).items()
            if isinstance(v, str) and v and k.lower() in ('authorization', 'x-api-key', 'api-key')
        ]
        return provider_cfg, base_url, headers, secrets

    def _invoke_tool(
        self,
        *,
        instructions: str,
        tool: dict[str, Any],
        prompt_text: str,
        images: list[tuple[str, str, str]],
        cancel: Any = None,
        on_delta: Callable[[str], None] | None = None,
    ) -> dict[str, Any]:
        raise_if_cancel_requested(cancel)
        provider_cfg, base_url, headers, secrets = self._resolve_endpoint()
        model = self.config.model or str(provider_cfg.get('model') or '')
        if not model:
            raise VisualPreflightError(f"No model configured for provider '{self.config.provider_id}'.")

        effort = self.config.reasoning_effort or None
        if uses_chat_completions_api(provider_cfg):
            raw_args, metrics = request_chat_completions_function(
                transport=self._transport,
                base_url=base_url,
                headers=headers,
                secrets=secrets,
                model=model,
                instructions=instructions,
                tool=tool,
                prompt_text=prompt_text,
                images=images,
                cancel=cancel,
                on_delta=on_delta,
                disable_thinking=chat_completions_thinking_disabled(provider_cfg),
            )
            self.last_call_metrics = metrics
            return _parse_args(raw_args, tool['name'])

        payload = build_responses_payload(
            model=model,
            instructions=instructions,
            tool=tool,
            prompt_text=prompt_text,
            images=images,
            provider_cfg=provider_cfg,
            reasoning_effort=effort,
        )
        url = base_url + '/responses'
        ws_allowed = bool(self.config.use_websocket and provider_cfg.get('responsesWebSocket') is True)
        if ws_allowed:
            if self._ws_session is None:
                self._ws_session = ResponsesWebSocketSession()
            if not self._ws_session.unavailable:
                try:
                    raw_args, metrics = self._ws_session.request_function(
                        http_url=url,
                        headers=headers,
                        payload=payload,
                        function_name=tool['name'],
                        timeout_sec=45.0,
                        cancel=cancel,
                        on_delta=on_delta,
                    )
                    self.last_call_metrics = metrics
                    return _parse_args(raw_args, tool['name'])
                except ResponsesWebSocketUnavailable:
                    self._ws_session.unavailable = True

        raw_args, metrics = execute_responses_http(
            transport=self._transport,
            url=url,
            headers=headers,
            payload_json=json.dumps(payload, ensure_ascii=False),
            function_name=tool['name'],
            secrets=secrets,
            cancel=cancel,
            sleep_fn=sleep_with_cancel,
            on_delta=on_delta,
        )
        self.last_call_metrics = metrics
        return _parse_args(raw_args, tool['name'])

    def decide(
        self,
        *,
        prompt_text: str,
        images: list[tuple[str, str, str]],
        mode: ActorMode = 'drive',
        cancel: Any = None,
        on_delta: Callable[[str], None] | None = None,
    ) -> FastActorDecision:
        instructions = {
            'drive': DESKTOP_DRIVE_INSTRUCTIONS,
            'background': DESKTOP_BACKGROUND_INSTRUCTIONS,
            'guide': DESKTOP_GUIDE_INSTRUCTIONS,
        }[mode]
        data = self._invoke_tool(
            instructions=instructions,
            tool=desktop_tool_schema(mode),
            prompt_text=prompt_text,
            images=images,
            cancel=cancel,
            on_delta=on_delta,
        )
        kind = str(data.get('kind') or 'blocked')
        if kind not in ('act_sequence', 'done', 'blocked', 'needs_confirmation', 'guide'):
            raise VisualResponseError(f'Unsupported desktop decision kind: {kind!r}')
        steps = data.get('steps') if isinstance(data.get('steps'), list) else []
        if mode == 'background':
            normalized = []
            for step in steps:
                if not isinstance(step, dict):
                    continue
                item = {'action': step.get('action'), 'element_index': step.get('element_index'), 'no_activate': True}
                if step.get('action') == 'set_value':
                    item['value'] = str(step.get('value') or '')
                elif step.get('action') == 'perform_secondary_action':
                    item['action_name'] = step.get('secondary_action') or 'invoke'
                normalized.append(item)
            steps = normalized
        return FastActorDecision(
            kind=kind,  # type: ignore[arg-type]
            summary=str(data.get('summary') or '').strip() or 'No summary.',
            steps=steps,
            window_index=data.get('window_index') if isinstance(data.get('window_index'), int) else None,
            inspect=data.get('inspect') if isinstance(data.get('inspect'), dict) else None,
            confirmation_reason=str(data.get('confirmation_reason') or ''),
            guide_text=str(data.get('guide_text') or ''),
        )

    def decide_live(
        self,
        *,
        prompt_text: str,
        images: list[tuple[str, str, str]],
        controls: tuple[str, ...],
        cancel: Any = None,
    ) -> LiveDecision:
        data = self._invoke_tool(
            instructions=LIVE_GAME_INSTRUCTIONS,
            tool=live_tool_schema(controls),
            prompt_text=prompt_text,
            images=images,
            cancel=cancel,
        )
        try:
            return LiveDecision.model_validate(data)
        except ValidationError as exc:
            raise VisualResponseError(f'Invalid live policy: {exc.errors()[0]["msg"]}') from exc

    def verify_goal(
        self,
        *,
        goal: str,
        claim: str,
        image: tuple[str, str, str] | list[tuple[str, str, str]],
        cancel: Any = None,
    ) -> GoalCheckResult:
        imgs = image if isinstance(image, list) else [image]
        prompt = f'User goal: {goal}\nActor completion claim: {claim}\nInspect the supplied frames carefully.'
        data = self._invoke_tool(
            instructions=VERIFY_GOAL_INSTRUCTIONS,
            tool=verify_goal_tool_schema(),
            prompt_text=prompt,
            images=imgs,
            cancel=cancel,
        )
        try:
            return GoalCheckResult.model_validate(data)
        except ValidationError as exc:
            raise VisualResponseError(f'Invalid goal check: {exc.errors()[0]["msg"]}') from exc

    def review(
        self,
        *,
        prompt_text: str,
        images: list[tuple[str, str, str]],
        cancel: Any = None,
    ) -> TemporalReviewResult:
        prompt = f'Review question: {prompt_text}\nFrames supplied: {len(images)} (1..{len(images)}).'
        data = self._invoke_tool(
            instructions=TEMPORAL_REVIEW_INSTRUCTIONS,
            tool=temporal_review_tool_schema(),
            prompt_text=prompt,
            images=images,
            cancel=cancel,
        )
        result = TemporalReviewResult.model_validate(data)
        check_frame_ids(result.frame_ids, len(images))
        return result


def _parse_args(raw: str, fn_name: str) -> dict[str, Any]:
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise VisualResponseError(f'{fn_name} returned invalid JSON arguments.') from exc
    if not isinstance(parsed, dict):
        raise VisualResponseError(f'{fn_name} arguments must be a JSON object.')
    return parsed
