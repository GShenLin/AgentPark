"""Resolve AgentProfile inference settings for internal, tool-free model tasks."""
from __future__ import annotations

from dataclasses import dataclass

from src.config_loader import ConfigLoader, ProviderNotFoundError
from src.local_model_bindings import runtime_profile_fields
from src.provider_models import resolve_provider_model
from src.providers import create_agent
from src.providers.agent_config import AgentConfig
from src.node_storage.profile_storage import (
    AGENT_PROFILE_DIR, ProfileStorageError, get_profile, profile_category_dir, validate_profile_id,
)


class AgentProfileUnavailable(ValueError):
    """The selected profile cannot currently be used for inference."""

    def __init__(self, message: str, *, settings_message: str = "请检查预设和模型提供商设置。"):
        super().__init__(message)
        self.settings_message = settings_message


@dataclass(frozen=True)
class AgentProfileInference:
    profile_id: str
    provider_id: str
    model_id: str
    system_prompt: str
    instruction: str
    thinking: str
    reasoning_effort: str
    reasoning_summary: str

    def instructions(self, task_instructions: str) -> str:
        # The internal task owns its output contract; profile guidance precedes it.
        return "\n\n".join(text for text in (self.system_prompt, self.instruction, task_instructions) if text)

    def create_agent(self, memory_path: str, task_instructions: str):
        return create_agent(
            self.provider_id, memory_file_path=memory_path,
            system_prompt=self.instructions(task_instructions), internal_memory_enabled=False,
            model_id=self.model_id,
            agent_config=AgentConfig(
                run_tools=False, web_search="disabled", stream=False,
                thinking=self.thinking, reasoning_effort=self.reasoning_effort,
                reasoning_summary=self.reasoning_summary,
            ),
        )


def resolve_agent_profile_inference(profile_id: str, *, creation: dict | None = None) -> AgentProfileInference:
    if not isinstance(profile_id, str):
        raise ValueError("AgentProfile profile_id must be a string")
    try:
        safe_id = validate_profile_id(profile_id)
        profile = get_profile(profile_category_dir(AGENT_PROFILE_DIR), safe_id)
    except (ValueError, ProfileStorageError) as exc:
        raise AgentProfileUnavailable(str(exc), settings_message="预设文件无法读取，请在专家预设中检查该预设。") from exc
    if profile is None:
        raise AgentProfileUnavailable(f"AgentProfile not found: {safe_id}", settings_message="找不到该预设，请重新选择。")
    if profile.get("node_type_id") != "agent_node":
        raise AgentProfileUnavailable(f"AgentProfile {safe_id} must use node_type_id agent_node",
                                      settings_message="此处需要对话智能体预设，请重新选择。")
    fields = profile.get("fields")
    if not isinstance(fields, dict):
        raise AgentProfileUnavailable(f"AgentProfile {safe_id} fields must be an object",
                                      settings_message="预设配置格式错误，请修改或重新选择预设。")

    try:
        fields = runtime_profile_fields(profile, creation)
    except (OSError, ValueError) as exc:
        raise AgentProfileUnavailable(str(exc), settings_message=f"本机模型配置无法读取：{exc}") from exc

    def text(key: str, default: str = "") -> str:
        value = fields.get(key, default)
        if not isinstance(value, str):
            raise AgentProfileUnavailable(f"AgentProfile {safe_id} field {key} must be a string",
                                          settings_message=f"预设中的「{key}」必须是文本。")
        return value.strip()

    provider_id = text("provider_id")
    if not provider_id:
        raise AgentProfileUnavailable(f"AgentProfile {safe_id} provider_id is required",
                                      settings_message="请在项目设置中选择本机默认模型，或为这个专家指定模型。")
    try:
        config = ConfigLoader().get_provider_config(provider_id)
        model_id = resolve_provider_model({**config, "id": provider_id}, text("model"))
    except ProviderNotFoundError as exc:
        raise AgentProfileUnavailable(str(exc), settings_message=(
            f"找不到模型提供商「{exc.provider_id}」。请检查项目设置中的本机模型选择。"
        )) from exc
    except (ValueError, FileNotFoundError) as exc:
        raise AgentProfileUnavailable(str(exc), settings_message=(
            f"模型提供商「{provider_id}」或所选模型配置有误。请检查模型提供商和预设设置。"
        )) from exc
    if not model_id:
        raise AgentProfileUnavailable(f"AgentProfile {safe_id} requires a configured model",
                                      settings_message="该预设没有可用模型，请配置后重试。")
    if "chat" not in config.get("supportmode", []):
        raise AgentProfileUnavailable(f"AgentProfile {safe_id} must support chat",
                                      settings_message="该预设的模型不支持对话，请选择支持对话的模型。")
    thinking = text("thinking", "disabled")
    if thinking not in {"enabled", "disabled"}:
        raise AgentProfileUnavailable(f"AgentProfile {safe_id} thinking must be enabled or disabled")
    effort = text("reasoning_effort", "high")
    if effort not in {"none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra", "auto"}:
        raise AgentProfileUnavailable(f"AgentProfile {safe_id} has invalid reasoning_effort: {effort}")
    summary = text("reasoning_summary")
    if summary not in {"", "auto", "concise", "detailed", "disabled"}:
        raise AgentProfileUnavailable(f"AgentProfile {safe_id} has invalid reasoning_summary: {summary}")
    return AgentProfileInference(safe_id, provider_id, model_id, text("system_prompt"),
                                 text("instruction"), thinking, effort, summary)
