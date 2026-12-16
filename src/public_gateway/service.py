from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass
from itertools import chain
from typing import Any

from src.cli_provider_runtime.gateway_dispatch import GatewayDispatchResult
from src.cli_provider_runtime.gateway_dispatch import dispatch_chat_completions
from src.cli_provider_runtime.gateway_dispatch import dispatch_messages
from src.cli_provider_runtime.gateway_dispatch import dispatch_responses
from src.cli_provider_runtime.images_dispatch import dispatch_images
from src.cli_provider_runtime.http_transport import UpstreamHttpError
from src.peer_network.egress_origin import egress_origin_scope
from src.provider_auth.codex_oauth import CodexOAuthError
from src.provider_auth.credentials import resolve_provider_request_credentials, uses_openai_oauth
from src.provider_auth.store import get_account
from src.providers.openai_realtime_voice import OpenAIRealtimeVoiceProvider

from .access_log import PublicGatewayAccessLog
from .store import PublicGatewayStore
from .billing import daily_billing_records, monthly_billing
from .usage_stats import BillingDevice, PublicGatewayUsageStore, UsageBreakdown
from .usage_stats import GatewayUsageAccumulator
from .protocols import IMAGE_PROTOCOLS, REALTIME_PROTOCOL


@dataclass(frozen=True)
class GatewayAuthorization:
    allowed: bool
    key_name: str | None = None
    key_id: str | None = None
    provider_id: str | None = None


class PublicGatewayService:
    def __init__(self, workspace_root: str | None = None, *, peer_service=None) -> None:
        self.store = PublicGatewayStore(workspace_root)
        self.usage_store = PublicGatewayUsageStore(self.store.workspace_root)
        self.peer_service = peer_service

    @property
    def workspace_root(self) -> str:
        return self.store.workspace_root

    def settings(self) -> dict[str, Any]:
        return self.store.snapshot()

    def access(self) -> dict[str, Any]:
        return {"requests": PublicGatewayAccessLog(self.workspace_root).recent_requests()}

    def usage(self, date_text: str, breakdown: UsageBreakdown) -> dict[str, Any]:
        return self.usage_store.aggregate(date_text, breakdown, device=self._billing_device(breakdown))

    def billing(self, month: str | None, breakdown: UsageBreakdown) -> dict[str, Any]:
        return monthly_billing(self.usage_store, month, breakdown, device=self._billing_device(breakdown))

    def task_billing(self, day: str, breakdown: UsageBreakdown) -> list[dict[str, Any]]:
        stats = self.usage_store.aggregate(day, breakdown, device=self._billing_device(breakdown), by_task=True)
        return daily_billing_records(stats)

    def _billing_device(self, breakdown: UsageBreakdown) -> BillingDevice | None:
        if breakdown != "device":
            return None
        peer = self.peer_service() if self.peer_service is not None else None
        if peer is None:
            raise RuntimeError("The workspace device identity is unavailable.")
        return BillingDevice(peer.identity.peer_id, peer.store.settings.display_name)

    def update_settings(self, payload: dict[str, Any]) -> dict[str, Any]:
        self.store.update_settings(payload)
        return self.settings()

    def replace_models(self, payload: dict[str, Any]) -> dict[str, Any]:
        self.store.replace_models(payload)
        return self.settings()

    def create_key(self, payload: dict[str, Any]) -> dict[str, Any]:
        created = self.store.create_key(payload)
        return {"created": created, "keys": self.store.list_keys()}

    def update_key(self, key_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        self.store.update_key(key_id, payload)
        return {"keys": self.store.list_keys()}

    def delete_key(self, key_id: str) -> dict[str, Any]:
        self.store.delete_key(key_id)
        return {"deleted": True, "keys": self.store.list_keys()}

    def authorize(self, authorization: str, x_api_key: str) -> GatewayAuthorization:
        config = self.store.load_config()
        bearer = ""
        scheme, separator, value = str(authorization or "").partition(" ")
        if separator and scheme.lower() == "bearer":
            bearer = value.strip()
        identity = self.store.authenticated_key(bearer or str(x_api_key or "").strip())
        if identity is None:
            return GatewayAuthorization(not config["requireApiKey"])
        key_id, key_name, provider_id = identity
        return GatewayAuthorization(True, key_name, key_id, provider_id)

    def models(self, provider_id: str | None = None, *, authenticated: bool = True) -> dict[str, Any]:
        return {
            "object": "list",
            "data": [
                {
                    "id": item["id"],
                    "object": "model",
                    "created": 0,
                    "owned_by": "agentpark",
                    "metadata": {
                        "providerId": item["providerId"],
                        "protocols": item["protocols"],
                        **({"voice": OpenAIRealtimeVoiceProvider.catalog()}
                           if REALTIME_PROTOCOL in item["protocols"] else {}),
                    },
                }
                for item in self.store.list_public_models(provider_id, authenticated=authenticated)
            ],
        }

    def route_metadata(self, protocol: str, model_id: str) -> dict[str, Any]:
        return self._route_metadata(*self.store.resolve_model(model_id, protocol))

    @staticmethod
    def _route_metadata(model: dict[str, Any], provider_config: dict[str, Any]) -> dict[str, Any]:
        return {
            "providerId": model["providerId"],
            "accountId": provider_config.get("authAccountId") or None,
            "resolvedAccountId": provider_config.get("resolvedAuthAccountId"),
            "accountProvider": str(provider_config.get("authProvider") or provider_config.get("type") or "").strip().lower(),
            "upstreamModel": str(provider_config.get("model") or ""),
            "providerType": str(provider_config.get("type") or ""),
            "authMode": str(provider_config.get("authMode") or ""),
        }

    def dispatch(
        self,
        protocol: str,
        payload: dict[str, Any],
        *,
        provider_id: str | None = None,
        on_route: Callable[[dict[str, Any]], None] | None = None,
    ) -> GatewayDispatchResult:
        model, provider_config = self.store.resolve_model(payload.get("model"), protocol, provider_id)
        provider_config = {**provider_config, "providerId": model["providerId"]}
        openai_oauth = uses_openai_oauth(provider_config) and protocol not in IMAGE_PROTOCOLS
        if openai_oauth:
            # Keep both attempts on the same account, even if its default changes.
            account = get_account("openai", provider_config.get("authAccountId") or None)
            if account is None:
                raise CodexOAuthError("OpenAI OAuth account is missing. Reauthorize it in Model Providers.")
            provider_config["authAccountId"] = account.id
            provider_config["resolvedAuthAccountId"] = account.id
        if on_route is not None:
            on_route(self._route_metadata(model, provider_config))

        def dispatch_once() -> GatewayDispatchResult:
            if protocol == "responses":
                result = dispatch_responses(provider_config, payload)
            elif protocol == "chat_completions":
                result = dispatch_chat_completions(provider_config, payload)
            elif protocol == "messages":
                result = dispatch_messages(provider_config, payload)
            elif protocol in IMAGE_PROTOCOLS:
                result = dispatch_images(provider_config, payload, protocol)
            else:
                raise ValueError(f"Unsupported Gateway protocol: {protocol!r}.")
            return _prime_stream(result)

        with egress_origin_scope(self.peer_service() if self.peer_service else None, f"gateway/{protocol}"):
            try:
                return dispatch_once()
            except UpstreamHttpError as exc:
                if not openai_oauth or exc.status != 401 or exc.output_started or not exc.rejected_access_token:
                    raise
                try:
                    resolve_provider_request_credentials(
                        provider_config, rejected_access_token=exc.rejected_access_token,
                    )
                except CodexOAuthError as refresh_error:
                    raise CodexOAuthError(
                        f"Provider '{model['providerId']}' OpenAI OAuth authorization was rejected (HTTP 401) "
                        "and could not be renewed. Reauthorize this account in Model Providers, then retry."
                    ) from refresh_error
                # Only an HTTP authentication rejection before output can reach here.
                # A second failure and all errors during stream consumption propagate.
                return dispatch_once()

    def test(self, payload: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise ValueError("Gateway test payload must be an object.")
        protocol = str(payload.get("protocol") or "responses").strip()
        if protocol == REALTIME_PROTOCOL:
            raise ValueError("Realtime voice calls require a WebRTC offer. Test the connection from an agent.")
        model = str(payload.get("model") or "").strip()
        prompt = str(payload.get("prompt") or "Reply with exactly: AgentPark gateway ready.").strip()
        if protocol == "responses":
            request = {"model": model, "input": prompt, "stream": False}
        elif protocol == "chat_completions":
            request = {
                "model": model,
                "messages": [{"role": "user", "content": prompt}],
                "stream": False,
            }
        elif protocol == "messages":
            request = {
                "model": model,
                "messages": [{"role": "user", "content": prompt}],
                "max_tokens": 128,
                "stream": False,
            }
        elif protocol in IMAGE_PROTOCOLS:
            request = {"model": model, "prompt": prompt, "stream": False}
            if protocol == "images_edits":
                request["images"] = payload.get("images")
        else:
            raise ValueError(f"Unsupported Gateway protocol: {protocol!r}.")
        provider_id = payload.get("providerId")
        if provider_id is not None and (not isinstance(provider_id, str) or not provider_id.strip()):
            raise ValueError("Gateway test providerId must be a Provider ID or null.")
        route: dict[str, Any] = {}
        result = self.dispatch(protocol, request, provider_id=provider_id, on_route=route.update)
        if result.json_body is None:
            raise RuntimeError("Gateway test unexpectedly returned a stream.")
        if 200 <= result.status < 300:
            usage = GatewayUsageAccumulator(protocol)
            usage.consume_json(result.json_body)
            usage.record_provider_pressure(route["providerId"])
        return {
            "ok": 200 <= result.status < 300,
            "status": result.status,
            "protocol": protocol,
            "model": model,
            "response": result.json_body,
        }


def _prime_stream(result: GatewayDispatchResult) -> GatewayDispatchResult:
    if result.stream is None:
        return result
    iterator = iter(result.stream)
    try:
        first = next(iterator)
    except StopIteration:
        stream = ()
    else:
        stream = _PrimedStream(first, iterator)
    return GatewayDispatchResult(
        status=result.status,
        content_type=result.content_type,
        stream=stream,
    )


class _PrimedStream:
    def __init__(self, first: bytes, iterator: Iterator[bytes]) -> None:
        self._upstream = iterator
        self._chunks = chain((first,), iterator)

    def __iter__(self) -> Iterator[bytes]:
        return self._chunks

    def close(self) -> None:
        close = getattr(self._upstream, "close", None)
        if close is not None:
            close()


__all__ = ["PublicGatewayService"]
