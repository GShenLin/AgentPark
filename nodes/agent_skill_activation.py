"""Prompt-cache-stable skill catalog projection and tail-appended active skill instructions."""
from __future__ import annotations

from collections.abc import Iterable

from nodes.agent_skill_loader import SkillDefinition
from src.runtime_cancellation import raise_if_cancel_requested
from src.skills.message_selection import SkillSelectionError


SKILL_ACTIVATION_CATALOG_TAG = "available_skill_activations"
ACTIVE_SKILL_INSTRUCTIONS_TAG = "active_skill_instructions"


def activate_requested_skills(
    agent: object, names: tuple[str, ...], cancel_source: object,
) -> tuple[SkillDefinition, ...]:
    if not names:
        return ()
    raise_if_cancel_requested(cancel_source)
    runtime = getattr(agent, "_agentpark_skill_runtime", None)
    if runtime is None:
        raise SkillSelectionError(f"Skills are not available on this node: {', '.join(names)}")
    return runtime.activate_requested(names)


def bind_deferred_skills(
    agent: object,
    skills: Iterable[SkillDefinition],
    *,
    role: str,
    mcp_settings: dict | None = None,
) -> None:
    definitions = list(skills or [])
    if not definitions:
        from src.runtime_context.agent_runtime_context import get_agent_runtime_context
        from src.skills.activation_state import clear_active_skills
        directory = get_agent_runtime_context(agent).node_directory
        if directory:
            clear_active_skills(directory)
        return
    registry = {
        skill.name: skill
        for skill in definitions
        if isinstance(skill.name, str) and skill.name.strip()
    }
    setattr(agent, "_agentpark_available_skills", registry)
    setattr(agent, "_agentpark_skill_activation_mcp_settings", dict(mcp_settings or {}))
    from nodes.agent_skill_runtime import SkillRuntime
    runtime = SkillRuntime(agent, registry, dict(mcp_settings or {}), role)
    agent._agentpark_skill_runtime = runtime
    runtime.restore()
    if hasattr(agent, "messages"):
        agent.messages[:] = refresh_skill_messages(agent, agent.messages)
    else:
        agent.Message(role, render_skill_context(agent), persist=False)
        active_block = render_active_skill_instructions(agent)
        if active_block:
            agent.Message(role, active_block, persist=False)


def render_skill_context(agent: object) -> str:
    """Render the immutable static skill catalog (never mutated on activate/deactivate)."""
    runtime = getattr(agent, "_agentpark_skill_runtime", None)
    if runtime is None:
        return ""
    lines = [
        f"<{SKILL_ACTIVATION_CATALOG_TAG}>",
        "For each user request, match the intended result and any attachments against the skill descriptions below. "
        "When a skill applies, use it proactively without waiting for the user to name it. "
        "Use an explicitly selected skill first when the user selects one.",
        "Activate a matching inactive skill with activate_skill before starting the work it covers. "
        "Follow the active skill's instructions, use its tools as needed, and verify the result before delivery. "
        "If no skill applies, use the appropriate available tools.",
        "Use deactivate_skill to close a skill. Activation lasts for this user turn unless scope is conversation. "
        "Reading files does not activate skills. Active skill instructions appear in the latest "
        f"<{ACTIVE_SKILL_INSTRUCTIONS_TAG}> block when any skill is active.",
    ]
    for skill in runtime.definitions.values():
        lines.extend([
            "<skill>",
            f"<name>{_escape(skill.name)}</name>",
            f"<description>{_escape(skill.description)}</description>",
            f"<path>{_escape(skill.path)}</path>",
            f"<activation_scope>{_escape(skill.activation_scope)}</activation_scope>",
            "</skill>",
        ])
    knowledge_context = getattr(agent, "_agentpark_knowledge_context", "")
    if knowledge_context:
        lines.append(knowledge_context)
    lines.append(f"</{SKILL_ACTIVATION_CATALOG_TAG}>")
    return "\n".join(lines)


def render_active_skill_instructions(agent: object) -> str:
    """Render currently active skills' instructions for tail placement (preserving KV prefix)."""
    runtime = getattr(agent, "_agentpark_skill_runtime", None)
    if runtime is None or not runtime.active:
        return ""
    lines = [f"<{ACTIVE_SKILL_INSTRUCTIONS_TAG}>"]
    for name in sorted(runtime.active):
        skill = runtime.definitions.get(name)
        if skill is None:
            continue
        lines.extend([
            "<skill>",
            f"<name>{_escape(skill.name)}</name>",
            "<state>active</state>",
            f"<activation_scope>{_escape(skill.activation_scope)}</activation_scope>",
            f"<instructions>{_escape(skill.content)}</instructions>",
            "</skill>",
        ])
    lines.append(f"</{ACTIVE_SKILL_INSTRUCTIONS_TAG}>")
    return "\n".join(lines)


def _strip_tagged_messages(messages: list, prefixes: tuple[str, ...]) -> list:
    output = []
    for message in messages:
        if not isinstance(message, dict):
            output.append(message)
            continue
        content = message.get("content")
        if isinstance(content, str) and content.startswith(prefixes):
            continue
        if isinstance(content, list):
            parts = [p for p in content if not (
                isinstance(p, dict) and str(p.get("text", "")).startswith(prefixes)
            )]
            if content and not parts:
                continue
            message = {**message, "content": parts}
        output.append(message)
    return output


def _make_message(role: str, text: str, *, responses: bool) -> dict:
    if responses:
        return {
            "type": "message",
            "role": role,
            "status": "completed",
            "content": [{"type": "input_text", "text": text}],
        }
    return {"role": role, "content": text}


def refresh_skill_messages(agent: object, messages: list, *, responses: bool = False) -> list:
    """Project immutable catalog at index 0 and append active instructions at tail to preserve KV cache."""
    catalog = render_skill_context(agent)
    if not catalog:
        return list(messages)
    role = agent._agentpark_skill_runtime.role
    catalog_prefix = f"<{SKILL_ACTIVATION_CATALOG_TAG}>"
    active_prefix = f"<{ACTIVE_SKILL_INSTRUCTIONS_TAG}>"

    catalog_item = _make_message(role, catalog, responses=responses)
    # Strip stale active blocks and any old catalog copies while preserving existing conversation order.
    stripped = _strip_tagged_messages(messages, (catalog_prefix, active_prefix))
    result = [catalog_item, *stripped]
    active_block = render_active_skill_instructions(agent)
    if active_block:
        result.append(_make_message(role, active_block, responses=responses))
    return result


def _escape(value: object) -> str:
    return str(value).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
