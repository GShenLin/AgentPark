from __future__ import annotations

from dataclasses import dataclass, field, replace
from pathlib import Path
import os
from typing import Any, Callable

from nodes.agent_mcp_loader import MCP_SERVER_NAME_LIST, merge_mcp_server_settings
from nodes.agent_plugin_loader import PLUGIN_NAME_LIST, PluginCapabilitySet, resolve_plugin_capabilities
from nodes.agent_skill_loader import (
    SKILL_NAME_LIST,
    SkillDefinition,
    collect_loaded_skill_dependencies,
    load_node_skills,
    default_skill_root,
    load_skill_directory,
)
from nodes.agent_tool_loader import TOOL_NAME_LIST
from src.knowledge.node_access import effective_knowledge_ids, selected_libraries
from src.name_lists import path_reference_key
from src.skills.builtins import DEFAULT_AGENT_SKILLS
from src.skills.message_selection import SkillSelectionError
from src.workspace_settings import get_workspace_root


SKILL_TOOL_MODULES = ("skill_activation_tools", "skill_resource_tools")


@dataclass(frozen=True)
class AgentCapabilityPlan:
    knowledge_libraries: tuple[dict, ...] = ()
    plugin_names: tuple[str, ...] = ()
    selected_skill_definitions: tuple[SkillDefinition, ...] = ()
    plugin_capabilities: PluginCapabilitySet = field(default_factory=PluginCapabilitySet)
    tool_names: tuple[str, ...] = ()
    mcp_server_names: tuple[str, ...] = ()
    mcp_settings: dict[str, Any] = field(default_factory=dict)

    def deferred_skills(self, *, memory_available: bool) -> tuple[SkillDefinition, ...]:
        by_name = {
            skill.name: skill
            for skill in (*self.selected_skill_definitions, *self.plugin_capabilities.skill_definitions)
            if memory_available or DEFAULT_AGENT_SKILLS.get(skill.name) != "chat_with_memory"
        }
        return tuple(by_name.values())

    def effective_tool_names(self, *, memory_available: bool) -> tuple[str, ...]:
        if self.deferred_skills(memory_available=memory_available):
            return self.tool_names
        return tuple(name for name in self.tool_names if name not in SKILL_TOOL_MODULES)

    def activation_names(self, references: tuple[str, ...], deferred: tuple[SkillDefinition, ...]) -> tuple[str, ...]:
        selected = {skill.reference: skill for skill in self.selected_skill_definitions}
        available = {skill.name: skill for skill in deferred}
        definitions = (*self.selected_skill_definitions, *self.plugin_capabilities.skill_definitions)
        names = []
        for reference in references:
            skill = selected.get(path_reference_key(reference))
            if (skill is None or available.get(skill.name) is not skill
                    or any(other.name == skill.name and other.path != skill.path for other in definitions)):
                raise SkillSelectionError(f"Skill is not available on this node or its name is already in use: {reference}")
            names.append(skill.name)
        return tuple(names)


def resolve_agent_capabilities(
    setting: Callable[[str, Any], Any],
    *,
    node_id: str,
    node_directory: Path | None = None,
    host_servers: dict[str, dict] | None = None,
    requested_references: tuple[str, ...] = (),
    include_default_interaction: bool = True,
    load_skills: Callable[..., list[SkillDefinition]] = load_node_skills,
    resolve_plugins: Callable[..., PluginCapabilitySet] = resolve_plugin_capabilities,
) -> AgentCapabilityPlan:
    plugin_names = PLUGIN_NAME_LIST.parse(setting("plugins", []))
    tool_names = TOOL_NAME_LIST.parse(setting("tools", []))
    plugin_capabilities = resolve_plugins(plugin_names, node_id=node_id)
    workspace = Path(get_workspace_root())
    libraries = selected_libraries(workspace, effective_knowledge_ids(
        workspace, setting("knowledge_ids", []), node_id=node_id, node_directory=node_directory))
    # Effective library selection owns Knowledge activation, including plugin references.
    plugin_capabilities = replace(plugin_capabilities,
        skill_definitions=tuple(skill for skill in plugin_capabilities.skill_definitions if skill.name != "knowledge"))
    selected_skill_names = SKILL_NAME_LIST.parse([
        *SKILL_NAME_LIST.parse(setting("skills", [])), *plugin_capabilities.skills, *requested_references,
    ])
    selected_skill_names = [name for name in selected_skill_names if name != "knowledge"]
    selected_skill_definitions = load_skills(selected_skill_names, node_id=node_id)
    if libraries:
        selected_skill_definitions.append(load_skill_directory(
            os.path.join(default_skill_root(), "knowledge"), node_id=node_id))
    selected_names = {skill.name for skill in selected_skill_definitions}
    selected_names.update(skill.name for skill in plugin_capabilities.skill_definitions)
    for name in DEFAULT_AGENT_SKILLS:
        if name == "user-interaction" and not include_default_interaction:
            continue
        if name not in selected_names:
            selected_skill_definitions.append(load_skill_directory(
                os.path.join(default_skill_root(), name), node_id=node_id))
    selected_skill_dependencies = collect_loaded_skill_dependencies(selected_skill_definitions)
    mcp_server_names = MCP_SERVER_NAME_LIST.parse(setting("mcp_servers", []))
    plugin_skill_dependencies = collect_loaded_skill_dependencies(plugin_capabilities.skill_definitions)
    skill_tool_modules = SKILL_TOOL_MODULES if (selected_skill_definitions or plugin_capabilities.skill_definitions) else ()
    merged_tools = TOOL_NAME_LIST.parse([
        *tool_names, *plugin_capabilities.tools, *skill_tool_modules,
    ])
    merged_mcp_server_names = MCP_SERVER_NAME_LIST.parse(
        [
            *mcp_server_names,
            *plugin_capabilities.mcp_servers,
            *(host_servers or {}),
        ]
    )
    mcp_settings = merge_mcp_server_settings(plugin_capabilities.mcp_server_configs)
    if host_servers:
        mcp_settings = merge_mcp_server_settings(host_servers, settings=mcp_settings)
    mcp_settings = merge_mcp_server_settings(selected_skill_dependencies.mcp_server_configs, settings=mcp_settings)
    mcp_settings = merge_mcp_server_settings(plugin_skill_dependencies.mcp_server_configs, settings=mcp_settings)

    return AgentCapabilityPlan(
        knowledge_libraries=tuple(libraries),
        plugin_names=tuple(plugin_names),
        selected_skill_definitions=tuple(selected_skill_definitions),
        plugin_capabilities=plugin_capabilities,
        tool_names=tuple(merged_tools),
        mcp_server_names=tuple(merged_mcp_server_names),
        mcp_settings=mcp_settings,
    )
