"""Synchronous native Agent turn. The connection owns routing and session locks."""
from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import CancelledError
from pathlib import Path

from functions.user_interaction_tools import ask_user, tips
from src.node_storage.node_memory_store import append_node_memory_entry, append_node_tool_call_entry
from src.runtime_cancellation import CancellationRequested, CancellationSignal, raise_if_cancel_requested
from src.tool.agent_host import AgentHost
from src.tool.tool_call_protocol import ToolCallEnvelope

from .content import user_message, validate_prompt
from .client_tools import ClientTools
from .events import TurnEvents, usage_from_sidecars
from .interaction import ClientInteraction
from .mcp import parse_servers, validate_mcp_servers

__all__ = ["run_turn", "validate_prompt", "validate_mcp_servers"]


def run_turn(
    *, directory: Path, graph_id: str, node_id: str, session_id: str, cwd: str,
    prompt: list[dict], mcp_servers: list[dict],
    emit: Callable[[dict], None], request: Callable[[str, dict], dict],
    cancelled: Callable[[], bool] | CancellationSignal, client_capabilities: dict,
    additional_directories: tuple[str, ...] = (),
    consume_steering: Callable[[], list[list[dict]]] | None = None,
    cleanup: Callable[[str, dict], dict] | None = None,
    begin_tool_call_cancellation: Callable[[str], CancellationSignal] | None = None,
    end_tool_call_cancellation: Callable[[str, CancellationSignal], None] | None = None,
) -> dict:
    from nodes.agent_node import Node

    memory, messages = str(directory / "memory.md"), str(directory / "messages.jsonl")
    events = TurnEvents(emit, lambda event: append_node_tool_call_entry(memory, messages, event))
    interaction = ClientInteraction(session_id, client_capabilities, request)
    tools = ClientTools(session_id, cwd, client_capabilities, request, cleanup, emit)

    def authorize(call: ToolCallEnvelope, implementation: Callable | None) -> bool:
        raise_if_cancel_requested(cancelled)
        # The built-in form and notification already require user interaction.
        # An unrelated implementation with the same name gets no exemption.
        if implementation is not ask_user and implementation is not tips:
            try:
                if not interaction.authorize(call):
                    return False
            except (CancellationRequested, CancelledError):
                raise
            except Exception as exc:
                events.handle({"type": "tool_call_end", "call_id": call.call_id,
                               "status": "failed", "error": f"Authorization failed: {exc}"})
                raise
        raise_if_cancel_requested(cancelled)
        events.authorized(call)
        tools.bind_call(call)
        return True

    def admit(blocks: list[dict]) -> dict:
        message = user_message(blocks, directory)
        append_node_memory_entry(memory, messages, "user", message)
        return message

    def consume() -> list[dict]:
        pending = []
        for blocks in consume_steering():
            message = admit(blocks)
            for block in blocks:
                emit({"sessionUpdate": "user_message_chunk", "content": block, "messageId": message["id"]})
            pending.append({"payload": message})
        return pending

    host = AgentHost(authorize, interaction.interact, parse_servers(mcp_servers, cwd), tools.register,
                     additional_directories)
    context = {
        "graph_id": graph_id, "node_instance_id": node_id, "access_role": "developer",
        "node_config_path": str(directory / "config.json"), "working_path": cwd,
        "memory_path": memory, "messages_path": messages, "agent_host": host,
        "stream_callback": events.handle, "cancel_event": cancelled,
        "consume_pending_user_inputs": consume if consume_steering is not None else None,
        "begin_tool_call_cancellation": begin_tool_call_cancellation,
        "end_tool_call_cancellation": end_tool_call_cancellation,
    }
    try:
        raise_if_cancel_requested(cancelled)
        result = Node().on_input(admit(prompt), context)
        raise_if_cancel_requested(cancelled)
        message = result["display_message"]
        sidecars = result.get("memory_sidecars", [])
        append_node_memory_entry(memory, messages, "assistant", message)
        for sidecar in sidecars:
            append_node_memory_entry(memory, messages, "metadata", sidecar)
        events.finish(message)
        usage = usage_from_sidecars(sidecars)
        return {"stopReason": events.stop_reason, **({"usage": usage} if usage else {})}
    except (CancellationRequested, CancelledError):
        events.abort("Cancelled")
        return {"stopReason": "cancelled"}
    except Exception:
        events.abort("Agent turn failed")
        raise
