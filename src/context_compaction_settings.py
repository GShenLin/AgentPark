"""Workspace-owned compaction policies, selected by the actual model ID."""
from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field, model_validator

from src.conversation_context.settings import ConversationSettings
from src.tool_context_compaction.tool_context_compaction_trigger import ToolContextCompactionLimits


class RuntimeCompactionSettings(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    toolContextCompactionEnabled: bool = False
    toolContextCompactionEveryToolCalls: int = Field(default=30, ge=0)
    toolContextCompactionInputTokens: int = Field(default=0, ge=0)
    toolContextCompactionCurrentInputTokens: int = Field(default=0, ge=0)
    toolContextCompactionOutputTokens: int = Field(default=0, ge=0)
    toolContextCompactionContextPercent: int = Field(default=0, ge=0, le=100)
    toolContextCompactionMaxPromptChars: int = Field(default=200000, ge=1000)
    toolContextCompactionMaxCandidateChars: int = Field(default=50000, ge=1000)
    toolContextCompactionReplacementMaxChars: int = Field(default=50000, ge=4000)
    toolResultSubmissionMaxChars: int = Field(default=50000, ge=1)
    modelContextWindowTokens: int = Field(default=0, ge=0)
    sessionContextCompactionEnabled: bool = False
    sessionContextCompactionThresholdPercent: int = Field(default=80, ge=1, le=100)
    sessionContextCompactionRetainPercent: int = Field(default=16, ge=1, le=100)
    sessionContextCompactionMaxAttempts: int = Field(default=3, ge=1, le=5)

    @model_validator(mode="after")
    def validate_limits(self) -> RuntimeCompactionSettings:
        if self.sessionContextCompactionEnabled and self.modelContextWindowTokens < 1:
            raise ValueError("整会话压缩需要填写正整数 modelContextWindowTokens")
        ToolContextCompactionLimits.from_provider_config(self.runtime_fields())
        return self

    def runtime_fields(self) -> dict:
        result = self.model_dump()
        for key in ("modelContextWindowTokens", "toolContextCompactionContextPercent"):
            if result[key] == 0:
                del result[key]
        return result


RUNTIME_COMPACTION_FIELDS = frozenset(RuntimeCompactionSettings.model_fields)


class CompactionPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    input_tokens: int = ConversationSettings.input_tokens
    retain_tokens: int = ConversationSettings.retain_tokens
    summary_tokens: int = ConversationSettings.summary_tokens
    profile_id: str = ConversationSettings.profile_id
    runtime: RuntimeCompactionSettings = Field(default_factory=RuntimeCompactionSettings)

    @model_validator(mode="after")
    def validate_history(self) -> CompactionPolicy:
        ConversationSettings.from_values(self.history_fields())
        return self

    def history_fields(self) -> dict:
        return {key: getattr(self, key) for key in ("input_tokens", "retain_tokens", "summary_tokens", "profile_id")}


class ModelCompactionPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    id: str = Field(min_length=1, pattern=r"^[A-Za-z0-9_-]+$")
    name: str = Field(min_length=1)
    model_ids: list[str] = Field(min_length=1)
    policy: CompactionPolicy

    @model_validator(mode="after")
    def validate_model_ids(self) -> ModelCompactionPolicy:
        if not self.name.strip():
            raise ValueError("压缩配置名称不能为空")
        if any(not value.strip() or value != value.strip() for value in self.model_ids):
            raise ValueError("模型 ID 不能为空或包含首尾空格")
        if len(set(self.model_ids)) != len(self.model_ids):
            raise ValueError("同一份压缩配置不能重复指定模型 ID")
        return self


class CompactionCatalog(CompactionPolicy):
    overrides: list[ModelCompactionPolicy] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_assignments(self) -> CompactionCatalog:
        ids = {"default"}
        assigned: set[str] = set()
        for entry in self.overrides:
            if entry.id in ids:
                raise ValueError(f"重复的压缩配置 ID: {entry.id}")
            overlap = assigned.intersection(entry.model_ids)
            if overlap:
                raise ValueError(f"模型 ID 只能分配到一份压缩配置: {', '.join(sorted(overlap))}")
            ids.add(entry.id)
            assigned.update(entry.model_ids)
        return self

    def resolve(self, model_id: str) -> CompactionPolicy:
        for entry in self.overrides:
            if model_id in entry.model_ids:
                return entry.policy
        return CompactionPolicy.model_validate(self.model_dump(exclude={"overrides"}))


def compaction_catalog(workspace: dict) -> CompactionCatalog:
    try:
        return CompactionCatalog.model_validate(workspace.get("conversationContext", {}))
    except ValueError as exc:
        raise ValueError(f"conversationContext: {exc}") from exc


def apply_compaction_policy(provider: dict, workspace: dict, model_id: str) -> dict:
    """Supply engine fields from one selected policy; Provider storage has no vote."""
    policy = compaction_catalog(workspace).resolve(model_id)
    clean = {key: value for key, value in provider.items() if key not in RUNTIME_COMPACTION_FIELDS}
    return {**clean, **policy.runtime.runtime_fields()}
