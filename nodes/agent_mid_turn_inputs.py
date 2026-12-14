"""Deliver follow-ups only after their explicit skill selections are active."""
from nodes.agent_mcp_loader import merge_mcp_server_settings, with_mcp_caller_context
from nodes.agent_message_adapter import build_agent_user_content
from nodes.agent_node_modes import capability_mode
from nodes.agent_provider_runtime import start_input_response
from nodes.agent_skill_loader import collect_loaded_skill_dependencies
from nodes.agent_support.capability_setup import AgentCapabilityPlan
from src.message_protocol import normalize_envelope
from src.name_lists import path_reference_key
from src.runtime_cancellation import raise_if_cancel_requested
from src.skills.message_selection import SkillSelectionError, requested_skills
from src.skills.turn_context import render_selected_skill


def _activate_selection(agent, references, *, context, run_request, run_mode, load_skills, cancel_source):
    if not references:
        return ()
    if context.get("access_role") != "developer" or not capability_mode(run_mode):
        raise SkillSelectionError("Explicit skill selection requires developer access and an Agent chat turn.")
    raise_if_cancel_requested(cancel_source)
    runtime = getattr(agent, "_agentpark_skill_runtime", None)
    existing = tuple(runtime.definitions.values()) if runtime else ()
    available = {path_reference_key(skill.reference) for skill in existing}
    missing = tuple(ref for ref in references if path_reference_key(ref) not in available)
    attach = context.get("attach_requested_skills")
    if runtime is None or (missing and (not callable(attach) or any(
            ref in {"knowledge", "node-memory"} for ref in missing))):
        raise SkillSelectionError(f"Skills are not available on this node: {', '.join(missing or references)}")
    added = tuple(load_skills(list(missing), node_id=run_request.agent_id)) if missing else ()
    definitions = (*existing, *added)
    plan = AgentCapabilityPlan(selected_skill_definitions=definitions)
    names = plan.activation_names(references, definitions)
    dependencies = collect_loaded_skill_dependencies(added)
    extra = with_mcp_caller_context(
        {"mcpServers": dependencies.mcp_server_configs},
        graph_id=run_request.graph_id, node_id=run_request.agent_id,
    )
    settings = merge_mcp_server_settings(extra["mcpServers"], settings=runtime.mcp_settings)
    raise_if_cancel_requested(cancel_source)
    invoked = runtime.activate_requested(names, definitions=added, mcp_settings=settings)
    if callable(attach):
        raise_if_cancel_requested(cancel_source)
        attach(references)
    return invoked


def build_mid_turn_consumer(agent, *, context, run_request, run_mode, public_base_url,
                            load_skills, cancel_source):
    def consume() -> list[dict]:
        messages = []
        accepted = []
        consume_pending = context.get("consume_pending_user_inputs")
        pending = list(consume_pending() or []) if callable(consume_pending) else []
        consume_group = context.get("consume_group_followups")
        if callable(consume_group):
            pending.extend({"payload": envelope} for envelope in consume_group())
        for item in pending:
            if not isinstance(item, dict):
                continue
            envelope = normalize_envelope(item.get("payload"), default_role="user")
            references = requested_skills(envelope)
            if references and item.get("_access_role") == "nondeveloper":
                raise SkillSelectionError("Explicit skill selection requires developer access.")
            invoked = _activate_selection(
                agent, references, context=context, run_request=run_request, run_mode=run_mode,
                load_skills=load_skills, cancel_source=cancel_source,
            )
            contents = [render_selected_skill(skill) for skill in invoked]
            content = build_agent_user_content(run_request.provider_id, run_mode, envelope, public_base_url)
            if content is not None and (not isinstance(content, str) or content.strip()) and content != []:
                contents.append(content)
            for content in contents:
                messages.append({"role": "user", "content": content})
            if contents:
                accepted.append(envelope)
        start_input_response(context, accepted)
        return messages

    return consume
