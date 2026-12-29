"""Declarative named role registry for in-node subagents."""
from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
from typing import Any

from src.runtime_context.agent_runtime_context import get_agent_runtime_context
from src.tool.subagent_contract import (
    DEFAULT_TIMEOUT_SEC,
    MAX_TIMEOUT_SEC,
    RESEARCH_TOOL_MODULES,
    SUBAGENT_MODES,
    WORKER_TOOL_MODULES,
)

FORBIDDEN_SUBAGENT_TOOL_MODULES = frozenset({
    "subagent_tools",
    "user_interaction_tools",
})
ALLOWED_RESEARCH_MODULES = frozenset(RESEARCH_TOOL_MODULES)
ALLOWED_WORKER_MODULES = frozenset(WORKER_TOOL_MODULES + ("workspace_exec",))


def _normalize_str_tuple(raw: object, *, field_name: str) -> tuple[str, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, (list, tuple)):
        raise ValueError(f"{field_name} must be a list of strings.")
    items: list[str] = []
    seen: set[str] = set()
    for entry in raw:
        if not isinstance(entry, str) or not entry.strip():
            raise ValueError(f"{field_name} entries must be non-empty strings.")
        cleaned = entry.strip()
        if cleaned not in seen:
            seen.add(cleaned)
            items.append(cleaned)
    return tuple(items)


_VALID_REASONING_EFFORTS = frozenset({"", "none", "minimal", "low", "medium", "high", "xhigh", "max"})


def _normalize_optional_str_tuple(raw: object, *, field_name: str) -> tuple[str, ...] | None:
    if raw is None:
        return None
    return _normalize_str_tuple(raw, field_name=field_name)


@dataclass(frozen=True)
class SubagentRoleDefinition:
    """Declarative role profile governing subagent mode, model, prompt, and tool whitelist."""

    name: str
    description: str
    mode: str = "research"
    instructions: str = ""
    provider_id: str = ""
    model_id: str = ""
    reasoning_effort: str = ""
    allowed_tool_modules: tuple[str, ...] | None = None
    allowed_skills: tuple[str, ...] = ()
    timeout_sec: int = DEFAULT_TIMEOUT_SEC

    def __post_init__(self) -> None:
        name = str(self.name or "").strip()
        if not name or len(name) > 80:
            raise ValueError("SubagentRoleDefinition.name must be 1..80 characters.")
        desc = str(self.description or "").strip()
        if not desc:
            raise ValueError(f"SubagentRoleDefinition {name!r} requires a non-empty description.")
        mode = str(self.mode or "").strip().lower()
        if mode not in SUBAGENT_MODES:
            raise ValueError(f"SubagentRoleDefinition {name!r} mode must be one of {sorted(SUBAGENT_MODES)}.")
        effort = str(self.reasoning_effort or "").strip().lower()
        if effort not in _VALID_REASONING_EFFORTS:
            raise ValueError(f"SubagentRoleDefinition {name!r} invalid reasoning_effort: {effort!r}")
        if isinstance(self.timeout_sec, bool) or not isinstance(self.timeout_sec, int):
            raise ValueError(f"SubagentRoleDefinition {name!r} timeout_sec must be an integer.")
        if not 5 <= self.timeout_sec <= MAX_TIMEOUT_SEC:
            raise ValueError(
                f"SubagentRoleDefinition {name!r} timeout_sec must be between 5 and {MAX_TIMEOUT_SEC}."
            )
        modules = _normalize_optional_str_tuple(self.allowed_tool_modules, field_name="allowed_tool_modules")
        skills = _normalize_str_tuple(self.allowed_skills, field_name="allowed_skills")
        if modules is not None:
            forbidden = set(modules) & FORBIDDEN_SUBAGENT_TOOL_MODULES
            if forbidden:
                raise ValueError(
                    f"SubagentRoleDefinition {name!r} cannot grant forbidden tool modules: {sorted(forbidden)}"
                )
            allowed_pool = ALLOWED_RESEARCH_MODULES if mode == "research" else ALLOWED_WORKER_MODULES
            disallowed = [m for m in modules if m not in allowed_pool]
            if disallowed:
                raise ValueError(
                    f"SubagentRoleDefinition {name!r} (mode={mode!r}) disallows tool modules: {disallowed}"
                )
        object.__setattr__(self, "name", name)
        object.__setattr__(self, "description", desc)
        object.__setattr__(self, "mode", mode)
        object.__setattr__(self, "instructions", str(self.instructions or "").strip())
        object.__setattr__(self, "provider_id", str(self.provider_id or "").strip())
        object.__setattr__(self, "model_id", str(self.model_id or "").strip())
        object.__setattr__(self, "reasoning_effort", effort)
        object.__setattr__(self, "allowed_tool_modules", modules)
        object.__setattr__(self, "allowed_skills", skills)

    @classmethod
    def from_dict(cls, raw: dict[str, Any], *, default_name: str = "") -> "SubagentRoleDefinition":
        if not isinstance(raw, dict):
            raise ValueError("Subagent role definition must be a JSON object.")
        name = str(raw.get("name") or default_name or "").strip()
        model_id = raw.get("model_id") if raw.get("model_id") is not None else raw.get("model", "")
        return cls(
            name=name,
            description=str(raw.get("description") or "").strip(),
            mode=str(raw.get("mode") or "research").strip().lower(),
            instructions=str(raw.get("instructions") or ""),
            provider_id=str(raw.get("provider_id") or ""),
            model_id=str(model_id or ""),
            reasoning_effort=str(raw.get("reasoning_effort") or ""),
            allowed_tool_modules=_normalize_optional_str_tuple(
                raw.get("allowed_tool_modules"),
                field_name="allowed_tool_modules",
            ),
            allowed_skills=_normalize_str_tuple(
                raw.get("allowed_skills"),
                field_name="allowed_skills",
            ),
            timeout_sec=int(raw.get("timeout_sec", DEFAULT_TIMEOUT_SEC)),
        )


DEFAULT_BUILTIN_ROLES: tuple[SubagentRoleDefinition, ...] = (
    SubagentRoleDefinition(
        name="research",
        description="Read-only codebase and document researcher for parallel surveys and investigations.",
        mode="research",
        allowed_tool_modules=RESEARCH_TOOL_MODULES,
        timeout_sec=DEFAULT_TIMEOUT_SEC,
    ),
    SubagentRoleDefinition(
        name="worker",
        description="Isolated implementation and verification worker with file edit and console tools.",
        mode="worker",
        allowed_tool_modules=WORKER_TOOL_MODULES + ("workspace_exec",),
        timeout_sec=DEFAULT_TIMEOUT_SEC,
    ),
)
_BUILTIN_ROLE_NAMES = frozenset(role.name for role in DEFAULT_BUILTIN_ROLES)


class SubagentRoleRegistry:
    """Registry of built-in and custom named subagent roles."""

    def __init__(self, roles: tuple[SubagentRoleDefinition, ...] | list[SubagentRoleDefinition] = ()) -> None:
        self._roles: dict[str, SubagentRoleDefinition] = {
            role.name: role for role in DEFAULT_BUILTIN_ROLES
        }
        self._custom_names: list[str] = []
        for role in roles:
            self.register(role)

    def register(
        self, role: SubagentRoleDefinition, *, replace: bool = True, allow_builtin_override: bool = True,
    ) -> SubagentRoleDefinition:
        if not isinstance(role, SubagentRoleDefinition):
            raise TypeError("register requires a SubagentRoleDefinition instance.")
        key = role.name
        lowered = key.lower()
        if not allow_builtin_override and lowered in _BUILTIN_ROLE_NAMES:
            raise ValueError(f"Workspace config cannot override built-in subagent role {key!r}.")
        existing_key = next((k for k in self._roles if k.lower() == lowered), None)
        if not replace and existing_key is not None:
            raise ValueError(f"Subagent role {key!r} is already registered.")
        if existing_key is not None and existing_key != key:
            self._roles.pop(existing_key, None)
            if existing_key in self._custom_names:
                self._custom_names.remove(existing_key)
        self._roles[key] = role
        builtin_map = {r.name: r for r in DEFAULT_BUILTIN_ROLES}
        if key not in self._custom_names and (lowered not in _BUILTIN_ROLE_NAMES or role != builtin_map.get(lowered)):
            self._custom_names.append(key)
        return role

    def get(self, name: str | None) -> SubagentRoleDefinition | None:
        key = str(name or "").strip()
        if not key:
            return None
        direct = self._roles.get(key)
        if direct is not None:
            return direct
        lowered = key.lower()
        for existing_key, role in self._roles.items():
            if existing_key.lower() == lowered:
                return role
        return None

    def require(self, name: str) -> SubagentRoleDefinition:
        role = self.get(name)
        if role is None:
            available = ", ".join(sorted(self._roles.keys()))
            raise ValueError(f"Unknown subagent role_name {name!r}. Available roles: {available}")
        return role

    def list_roles(self) -> tuple[SubagentRoleDefinition, ...]:
        return tuple(self._roles.values())

    def custom_roles(self) -> tuple[SubagentRoleDefinition, ...]:
        return tuple(self._roles[name] for name in self._custom_names if name in self._roles)

    def has_custom_roles(self) -> bool:
        return bool(self._custom_names)

    def format_roles_summary(self) -> str:
        lines = []
        for role in self.list_roles():
            extras: list[str] = [f"mode={role.mode}"]
            if role.model_id:
                extras.append(f"model={role.model_id}")
            if role.allowed_tool_modules:
                extras.append(f"tools={','.join(role.allowed_tool_modules)}")
            lines.append(f"- {role.name} ({'; '.join(extras)}): {role.description}")
        return "\n".join(lines)

    def load_config(self, config: Any, *, allow_builtin_override: bool = True) -> "SubagentRoleRegistry":
        if config is None:
            return self
        entries: Any = config
        if isinstance(config, dict):
            for key in ("subagent_roles", "subagentRoles", "roles"):
                if key in config:
                    entries = config[key]
                    break
        if entries is None:
            return self
        if isinstance(entries, list):
            for item in entries:
                self.register(SubagentRoleDefinition.from_dict(item), allow_builtin_override=allow_builtin_override)
            return self
        if isinstance(entries, dict):
            for role_name, item in entries.items():
                if not isinstance(item, dict):
                    raise ValueError(f"Subagent role {role_name!r} config must be an object.")
                self.register(
                    SubagentRoleDefinition.from_dict(item, default_name=str(role_name)),
                    allow_builtin_override=allow_builtin_override,
                )
            return self
        raise ValueError("Subagent roles config must be a list or mapping of role definitions.")

    @classmethod
    def from_config(cls, config: Any) -> "SubagentRoleRegistry":
        return cls().load_config(config)

    @classmethod
    def from_json_file(cls, path: str | Path, *, missing_ok: bool = False) -> "SubagentRoleRegistry":
        file_path = Path(path)
        if not file_path.exists():
            if missing_ok:
                return cls()
            raise FileNotFoundError(f"Subagent roles file not found: {file_path}")
        try:
            raw = json.loads(file_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise ValueError(f"Invalid JSON in subagent roles file {file_path}: {exc}") from exc
        return cls.from_config(raw)


def resolve_subagent_role_registry(parent_agent: object) -> SubagentRoleRegistry:
    """Resolve effective SubagentRoleRegistry from agent attribute, workspace, and node config."""
    explicit = getattr(parent_agent, "subagent_role_registry", None)
    if isinstance(explicit, SubagentRoleRegistry):
        return explicit

    registry = SubagentRoleRegistry()
    if parent_agent is None:
        return registry

    ctx = get_agent_runtime_context(parent_agent)
    for root, allow_override in ((ctx.workspace_root, False), (ctx.node_directory, True)):
        if not root:
            continue
        for rel in (Path(".agentpark") / "subagent_roles.json", Path("subagent_roles.json")):
            candidate = Path(root) / rel
            if candidate.is_file():
                raw = json.loads(candidate.read_text(encoding="utf-8"))
                registry.load_config(raw, allow_builtin_override=allow_override)

    cfg = getattr(parent_agent, "config", None)
    if isinstance(cfg, dict):
        for key in ("subagent_roles", "subagentRoles"):
            if key in cfg and cfg[key] is not None:
                registry.load_config(cfg[key])
    return registry


def hydrate_named_role(spec: Any, parent_agent: object, registry: SubagentRoleRegistry | None) -> Any:
    from src.tool.subagent_contract import SubagentSpec

    if not spec.role_name:
        return spec
    if spec.allowed_tool_modules is not None or spec.instructions or spec.provider_id or spec.reasoning_effort:
        return spec
    active_registry = registry if isinstance(registry, SubagentRoleRegistry) else resolve_subagent_role_registry(parent_agent)
    role_def = active_registry.require(spec.role_name)
    if spec.mode != role_def.mode:
        raise ValueError(f"mode {spec.mode!r} conflicts with named role {role_def.name!r} (mode={role_def.mode!r}).")
    return SubagentSpec(
        role=spec.role or role_def.name,
        task=spec.task,
        mode=role_def.mode,
        context=spec.context,
        model=spec.model or role_def.model_id,
        timeout_sec=spec.timeout_sec,
        role_name=role_def.name,
        instructions=role_def.instructions,
        provider_id=role_def.provider_id,
        reasoning_effort=role_def.reasoning_effort,
        allowed_tool_modules=role_def.allowed_tool_modules,
        allowed_skills=role_def.allowed_skills,
    )


def attach_subagent_tools(sub_agent: object, spec: Any, parent_ctx: Any) -> None:
    from src.access_policy import nondeveloper_filtered_tools
    from src.tool.access_filter import NONDEVELOPER_ROLE, filter_registered_agent_tools

    if spec.allowed_tool_modules is not None:
        forbidden = set(spec.allowed_tool_modules) & FORBIDDEN_SUBAGENT_TOOL_MODULES
        if forbidden:
            raise ValueError(f"Subagent cannot grant forbidden tool modules: {sorted(forbidden)}")
        allowed_pool = ALLOWED_RESEARCH_MODULES if spec.mode == "research" else ALLOWED_WORKER_MODULES
        disallowed = [m for m in spec.allowed_tool_modules if m not in allowed_pool]
        if disallowed:
            raise ValueError(f"Subagent mode {spec.mode!r} disallows tool modules: {disallowed}")
        modules = tuple(m for m in spec.allowed_tool_modules if m != "workspace_exec")
        include_workspace_exec = spec.mode == "worker" and "workspace_exec" in spec.allowed_tool_modules
    else:
        modules = RESEARCH_TOOL_MODULES if spec.mode == "research" else WORKER_TOOL_MODULES
        include_workspace_exec = spec.mode == "worker"

    for module_name in modules:
        sub_agent.addTool(module_name)
    if include_workspace_exec:
        from src.tool.workspace_exec_tools import workspace_exec, workspace_exec_declaration
        sub_agent.tools.register_external_tool(workspace_exec_declaration, workspace_exec)
    if parent_ctx.access_role == NONDEVELOPER_ROLE:
        filtered = nondeveloper_filtered_tools(parent_ctx.workspace_root or None)
        if filtered:
            filter_registered_agent_tools(sub_agent, filtered)


def propagate_parent_policies(parent_agent: object, sub_agent: object) -> Any:
    host = getattr(parent_agent, "_agentpark_host", None)
    if host is not None:
        sub_agent._agentpark_host = host
    parent_own_pipeline = getattr(parent_agent, "pre_tool_use", None) or getattr(parent_agent, "_pre_tool_use", None)
    if parent_own_pipeline is not None and parent_own_pipeline is not getattr(host, "pre_tool_use", None):
        sub_agent.pre_tool_use = parent_own_pipeline
    for attr in ("permission_policy", "domain_policy"):
        val = getattr(parent_agent, attr, None)
        if val is not None:
            setattr(sub_agent, attr, val)
    return host


__all__ = [
    "ALLOWED_RESEARCH_MODULES",
    "ALLOWED_WORKER_MODULES",
    "DEFAULT_BUILTIN_ROLES",
    "FORBIDDEN_SUBAGENT_TOOL_MODULES",
    "SubagentRoleDefinition",
    "SubagentRoleRegistry",
    "attach_subagent_tools",
    "hydrate_named_role",
    "propagate_parent_policies",
    "resolve_subagent_role_registry",
]
