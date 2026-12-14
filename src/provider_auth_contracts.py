"""Layer 0 provider-auth constants and credential resolution hook."""
from __future__ import annotations

from importlib import import_module
from typing import Any, Callable


OAUTH_BETA = "claude-code-20250219,oauth-2025-04-20"
CLAUDE_CODE_SYSTEM_INSTRUCTION = "You are a Claude agent, built on Anthropic's Claude Agent SDK."

_CREDENTIALS_RESOLVER: Callable[..., Any] | None = None


def register_credentials_resolver(resolver: Callable[..., Any]) -> None:
    global _CREDENTIALS_RESOLVER
    _CREDENTIALS_RESOLVER = resolver


def resolve_provider_request_credentials(
    config: dict, *, force_refresh: bool = False, rejected_access_token: str | None = None,
):
    resolver = _CREDENTIALS_RESOLVER
    if resolver is None:
        resolver = getattr(import_module("src.provider_auth.credentials"), "resolve_provider_request_credentials")
    return resolver(
        config,
        force_refresh=force_refresh,
        rejected_access_token=rejected_access_token,
    )


__all__ = [
    "CLAUDE_CODE_SYSTEM_INSTRUCTION",
    "OAUTH_BETA",
    "register_credentials_resolver",
    "resolve_provider_request_credentials",
]
