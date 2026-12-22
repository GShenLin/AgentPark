"""Replace stale workspace instructions in each provider's next model request."""
from src.runtime_context.agent_environment_context import (
    build_agent_environment_context, format_agent_environment_context, is_agent_environment_context_text,
)
from src.runtime_context.agent_project_instructions import (
    build_agent_project_instructions_context, format_agent_project_instructions_context,
    is_agent_project_instructions_text, PROJECT_INSTRUCTIONS_REPLACEMENT_NOTICE,
    PROJECT_INSTRUCTIONS_REMOVAL_NOTICE,
)
from src.runtime_context.agent_runtime_context import get_agent_runtime_context
from src.runtime_context.deferred_context import DEFERRED_CONTEXT_ATTR, DeferredContextRegistry


PREFIX = "<execution_workspace_update>"
DEFERRED_MANIFEST_PREFIX = "<deferred_context_keys>"
DEFERRED_MANIFEST_SUFFIX = "</deferred_context_keys>"
DEFERRED_MANIFEST_MARKER = "<!-- agentpark:deferred_context_manifest -->"


def _is_deferred_manifest(value):
    return (
        isinstance(value, str)
        and value.startswith(DEFERRED_MANIFEST_MARKER + "\n" + DEFERRED_MANIFEST_PREFIX)
        and value.rstrip().endswith(DEFERRED_MANIFEST_SUFFIX)
    )


def _strip_deferred_manifest(messages):
    cleaned = []
    for message in messages:
        if not isinstance(message, dict):
            cleaned.append(message)
            continue
        content = message.get("content")
        if _is_deferred_manifest(content):
            continue
        if isinstance(content, list):
            parts = [
                part for part in content
                if not (isinstance(part, dict) and _is_deferred_manifest(part.get("text")))
            ]
            if content and not parts:
                continue
            if len(parts) != len(content):
                message = {**message, "content": parts}
        cleaned.append(message)
    return cleaned


def _attach_deferred_manifest(agent, messages, *, responses: bool):
    base = _strip_deferred_manifest(messages)
    registry = getattr(agent, DEFERRED_CONTEXT_ATTR, None)
    if not isinstance(registry, DeferredContextRegistry) or not registry.has_entries():
        return base
    manifest = registry.render_manifest_block()
    if not manifest:
        return base
    tagged = f"{DEFERRED_MANIFEST_MARKER}\n{manifest}"
    if responses:
        item = {"type": "message", "role": "user", "content": [{"type": "input_text", "text": tagged}]}
    else:
        item = {"role": "system", "content": tagged}
    return [item, *base]


def _workspace_text(value):
    return isinstance(value, str) and (
        value.startswith(PREFIX) or is_agent_environment_context_text(value)
        or is_agent_project_instructions_text(value)
    )


def refresh_execution_messages(agent, messages, *, responses=False):
    context = get_agent_runtime_context(agent)
    if not context.execution_workspace:
        # Responses supplies the initial environment in its own request builder.
        # Hosted chat models also need the client's cwd and ordered roots.
        if responses or getattr(agent, "_agentpark_host", None) is None:
            return _attach_deferred_manifest(agent, list(messages), responses=responses)
        environment = format_agent_environment_context(build_agent_environment_context(agent))
        current = [m for m in messages if not (
            isinstance(m, dict) and m.get("role") == "system" and is_agent_environment_context_text(m.get("content"))
        )]
        return _attach_deferred_manifest(agent, [{"role": "system", "content": environment}, *current], responses=False)
    environment = format_agent_environment_context(build_agent_environment_context(agent))
    instructions = build_agent_project_instructions_context(agent)
    notice = (PROJECT_INSTRUCTIONS_REPLACEMENT_NOTICE if instructions.get("text")
              else PROJECT_INSTRUCTIONS_REMOVAL_NOTICE)
    texts = [
        PREFIX + "\nCurrent execution workspace; replaces prior device, shell, directory and project context."
        "\n</execution_workspace_update>",
        environment, format_agent_project_instructions_context(instructions, notice=notice),
    ]
    output = []
    for message in messages:
        if not isinstance(message, dict) or message.get("role") not in {"user", "system", "developer"}:
            output.append(message)
            continue
        content = message.get("content")
        if _workspace_text(content):
            continue
        if isinstance(content, list):
            parts = [part for part in content if not (
                isinstance(part, dict) and _workspace_text(part.get("text"))
            )]
            if content and not parts:
                continue
            message = {**message, "content": parts}
        output.append(message)
    prefix = []
    for text in texts:
        item = {"role": "user", "content": text}
        if responses:
            item = {"type": "message", "role": "user",
                    "content": [{"type": "input_text", "text": text}]}
        prefix.append(item)
    return _attach_deferred_manifest(agent, [*prefix, *output], responses=responses)
