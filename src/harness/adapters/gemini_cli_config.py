"""Configuration and environment builder for the official Gemini CLI harness."""
from __future__ import annotations

from dataclasses import dataclass
import os

from src.node_storage.node_config_service import read_node_config_optional
from src.provider_auth.credentials import resolve_provider_api_key

APPROVAL_MODES = ("default", "auto_edit", "yolo", "plan")


@dataclass(frozen=True)
class GeminiCliOptions:
    approval_mode: str = "auto_edit"


def gemini_cli_options(context) -> GeminiCliOptions:
    config = read_node_config_optional(context.config_path) if os.path.isfile(context.config_path) else {}
    values = {**context.values, **(config if isinstance(config, dict) else {})}
    raw_mode = values.get("approval_mode", "auto_edit")
    if not isinstance(raw_mode, str) or raw_mode not in APPROVAL_MODES:
        raise ValueError("Gemini CLI approval_mode must be default, auto_edit, yolo, or plan.")
    return GeminiCliOptions(approval_mode=raw_mode)


def build_gemini_cli_env(base_env: dict[str, str], request) -> dict[str, str]:
    """Prepare child environment variables according to auth_mode (`native` or `provider`)."""
    env = dict(base_env)
    env.pop("AGENTPARK_HARNESS_TOKEN", None)
    if request.auth_mode == "native":
        return env
    if request.binding is None:
        raise ValueError("Gemini CLI provider auth mode requires a configured provider binding.")
    cfg = request.binding.request_config()
    provider_type = str(cfg.get("type") or "").strip().lower()
    if provider_type != "gemini":
        raise ValueError(
            f"Gemini CLI in 'provider' mode requires a Gemini provider (got {provider_type or '<empty>'!r}); "
            "switch auth_mode to 'native' to use your local Google subscription."
        )
    provider_auth = str(cfg.get("authMode") or "api_key").strip().lower()
    if provider_auth == "vertex_adc":
        env["GOOGLE_GENAI_USE_VERTEXAI"] = "true"
        env.pop("GEMINI_API_KEY", None)
        project = str(cfg.get("vertexProject") or "").strip()
        if project:
            env["GOOGLE_CLOUD_PROJECT"] = project
        location = str(cfg.get("vertexLocation") or "").strip()
        if location:
            env["GOOGLE_CLOUD_LOCATION"] = location
        creds_path = str(cfg.get("googleCredentialsPath") or "").strip()
        if creds_path:
            env["GOOGLE_APPLICATION_CREDENTIALS"] = os.path.expanduser(creds_path)
        return env

    env.pop("GOOGLE_GENAI_USE_VERTEXAI", None)
    env["GEMINI_API_KEY"] = resolve_provider_api_key(cfg)
    base_url = str(cfg.get("baseUrl") or "").strip()
    if base_url:
        env["GOOGLE_GEMINI_BASE_URL"] = base_url
    return env


__all__ = ["APPROVAL_MODES", "GeminiCliOptions", "build_gemini_cli_env", "gemini_cli_options"]
