"""Standalone bridge executed by Hermes's Python, never imported into AgentPark's environment.

The real Hermes SDK owns inference and tool execution. This bridge owns the JSONL wire contract
and atomic conversation snapshot while one native agent survives successive turns.
"""
from __future__ import annotations

from contextlib import closing, redirect_stdout
import json
import os
from pathlib import Path
import sys
import threading
import uuid


CONVERSATION_INSTRUCTION = (
    "AgentPark conversation continuity: the supplied earlier user, assistant, and tool messages "
    "are this node's current conversation, carried across turns. Use those messages as primary "
    "evidence when the user asks what we previously or recently discussed: answer with a direct "
    "recap of the visible exchange. Use session_search for conversations outside the supplied "
    "history. Its browse mode excludes the current live session, so zero results only means "
    "no other sessions were returned; it says nothing about the messages already in context. "
    "Never describe the current conversation as missing or unavailable when its messages are "
    "present. If an earlier assistant claimed there was no history but earlier messages are "
    "visible, correct that claim and recap the messages instead of repeating it. Do not "
    "speculate about a device or profile change without evidence."
)


def completed_turn(result: object) -> tuple[str, list[dict]]:
    if not isinstance(result, dict):
        raise ValueError("Hermes run_conversation must return a result object.")
    if result.get("failed") or result.get("error") or result.get("interrupted") or result.get("completed") is not True:
        raise RuntimeError(f"Hermes turn failed: {result.get('error') or result.get('turn_exit_reason') or result.get('final_response')}")
    if result.get("cleanup_errors"):
        raise RuntimeError(f"Hermes cleanup failed: {result['cleanup_errors']}")
    final = result.get("final_response")
    messages = result.get("messages")
    if not isinstance(final, str) or not isinstance(messages, list) or not all(
            isinstance(message, dict) and isinstance(message.get("role"), str) for message in messages):
        raise ValueError("Hermes result requires final_response and conversation messages.")
    return final, messages


def flush_history(agent, messages: list[dict]) -> None:
    # Hermes logs some persistence failures and returns False. They must reach the
    # host instead of reporting a successful turn whose searchable history was lost.
    if agent._flush_messages_to_session_db(messages) is not True:
        raise RuntimeError("Hermes could not persist conversation messages to its session database.")


def tool_failed(result: object) -> bool:
    # Native Hermes tool results are normally serialized JSON, including errors.
    if isinstance(result, str):
        try:
            result = json.loads(result)
        except json.JSONDecodeError:
            return False  # Plain text is also a valid native tool output.
    return isinstance(result, dict) and bool(result.get("error"))


def main() -> None:
    wire = sys.stdout
    lock = threading.Lock()

    def emit(event: dict) -> None:
        with lock:
            wire.write(json.dumps(event, ensure_ascii=False) + "\n")
            wire.flush()

    try:
        from hermes_protocol import PROTOCOL_VERSION
        request = json.loads(sys.stdin.readline())
        if not isinstance(request, dict) or request.get("type") != "initialize":
            raise ValueError("Hermes runner input must be an object.")
        if type(request.get("protocol_version")) is not int or request["protocol_version"] != PROTOCOL_VERSION:
            raise ValueError(f"Hermes bridge protocol mismatch: runner={PROTOCOL_VERSION}, host={request.get('protocol_version')}")
        for key in ("model", "base_url", "instruction", "state_dir", "reasoning_effort"):
            if not isinstance(request.get(key), str):
                raise ValueError(f"Hermes runner requires string {key}.")
        state_path = Path(request["state_dir"]) / "conversation.json"
        history = []
        receipts = []
        session_id = "agentpark-" + uuid.uuid4().hex
        if state_path.exists():
            state = json.loads(state_path.read_text(encoding="utf-8"))
            if (not isinstance(state, dict) or state.get("schema") not in (1, 2)
                    or not isinstance(state.get("session_id"), str) or not state["session_id"]
                    or not isinstance(state.get("messages"), list)
                    or not all(isinstance(message, dict) and isinstance(message.get("role"), str)
                               for message in state["messages"])):
                raise ValueError("Invalid Hermes conversation snapshot.")
            history, session_id = state["messages"], state["session_id"]
            # Schema 1 predates background delivery receipts. Preserve its native
            # conversation while upgrading at the next successful atomic save.
            if state["schema"] == 2:
                receipts = state.get("completion_receipts")
                if not isinstance(receipts, list) or not all(isinstance(item, str) and item for item in receipts):
                    raise ValueError("Invalid Hermes completion receipts.")

        def text_delta(text):
            if text is not None:
                if not isinstance(text, str):
                    raise ValueError("Hermes text delta must be a string.")
                emit({"type": "text", "text": text})

        def thinking(text):
            if not isinstance(text, str):
                raise ValueError("Hermes reasoning delta must be a string.")
            emit({"type": "thinking", "text": text})

        def assistant_message(text, *, already_streamed=False):
            if not isinstance(text, str):
                raise ValueError("Hermes assistant message must be a string.")
            if not text.strip():
                return ""
            message_id = uuid.uuid4().hex
            emit({"type": "assistant_message", "id": message_id, "text": text})
            return message_id

        def tool_start(call_id, name, arguments):
            emit({"type": "tool_start", "id": call_id, "name": name, "arguments": arguments})

        def tool_end(call_id, name, arguments, result):
            emit({"type": "tool_end", "id": call_id, "name": name, "output": result,
                  "error": tool_failed(result)})

        # Hermes diagnostics and imports must never mix with our structured stdout.
        with redirect_stdout(sys.stderr):
            from hermes_state import SessionDB
            from run_agent import AIAgent
            from hermes_completion import CompletionInbox
            from hermes_input import HermesInput
            # One database handle per runner, shared by inference and native recall.
            # The runner owns the handle; the SDK owns transcript serialization/dedup.
            with closing(SessionDB(db_path=Path(request["state_dir"]) / "home" / "state.db")) as session_db:
                saved_session = session_db.get_session(session_id)
                if saved_session and saved_session.get("end_reason") == "agent_close":
                    # Resume the selected conversation after a previous SDK owner closed it.
                    # Compression/reset boundaries must retain their native meaning.
                    session_db.reopen_session(session_id)
                agent = AIAgent(
                    model=request["model"], base_url=request["base_url"],
                    api_key=os.environ["AGENTPARK_HARNESS_TOKEN"], provider="custom", api_mode="codex_responses",
                    requested_provider="custom:agentpark", quiet_mode=True, session_id=session_id,
                    session_db=session_db,
                    reasoning_config=({"enabled": True, "effort": request["reasoning_effort"]}
                                      if request["reasoning_effort"] else None),
                    # The local gateway owns the provider vocabulary. Hermes's
                    # Codex model catalog must not clamp a provider's max to xhigh.
                    request_overrides=({"reasoning": {"effort": request["reasoning_effort"]}}
                                       if request["reasoning_effort"] else None),
                    ephemeral_system_prompt="\n\n".join(filter(None, [request["instruction"], CONVERSATION_INSTRUCTION])),
                    stream_delta_callback=text_delta, reasoning_callback=thinking,
                    interim_assistant_callback=assistant_message,
                    tool_start_callback=tool_start, tool_complete_callback=tool_end,
                    skip_background_review=True,
                )
                try:
                    agent.session_cwd = os.getcwd()
                    # Ending this subprocess is not ending the node's conversation.
                    agent._end_session_on_close = False
                    if history:
                        # Restore any snapshot messages not yet in native storage before
                        # Hermes treats conversation_history as already durable.
                        flush_history(agent, history)
                    completions = CompletionInbox(session_db, session_id)
                    inputs = HermesInput(sys.stdin, agent, emit)
                    emit({"type": "ready", "protocol_version": PROTOCOL_VERSION})
                    while (prompt := inputs.next_turn()) is not None:
                        delivery = None
                        while True:
                            try:
                                result = inputs.run(user_message=prompt, conversation_history=history, task_id=session_id)
                                final, messages = completed_turn(result)
                                flush_history(agent, messages)
                                session_id = agent.session_id
                                if not isinstance(session_id, str) or not session_id:
                                    raise ValueError("Hermes returned an invalid session identity.")
                                completions.bind(session_id)
                                next_receipts = list(receipts)
                                if delivery and delivery.receipt and delivery.receipt not in next_receipts:
                                    next_receipts.append(delivery.receipt)
                                temporary = state_path.with_suffix(".tmp")
                                temporary.write_text(json.dumps({"schema": 2, "session_id": session_id,
                                    "messages": messages, "completion_receipts": next_receipts},
                                    ensure_ascii=False), encoding="utf-8")
                                os.replace(temporary, state_path)
                                history, receipts = messages, next_receipts
                                final_message_id = assistant_message(final)
                                # Commit the receipt with the conversation BEFORE the ledger
                                # ack. A crash between these writes replays only the ack.
                                if delivery:
                                    completions.acknowledge(delivery)
                                    delivery = None
                            except BaseException:
                                if delivery:
                                    completions.release(delivery)
                                raise
                            prompt = inputs.take_pending()
                            if prompt is not None:
                                continue
                            wait_id = "completion-" + uuid.uuid4().hex
                            waiting = False

                            def show_wait():
                                nonlocal waiting
                                if not waiting:
                                    emit({"type": "tool_start", "id": wait_id, "name": "delegate_task_completion",
                                          "arguments": {"session_id": session_id, "phase": "waiting"}})
                                    waiting = True

                            delivery = completions.take(show_wait, has_input=inputs.has_pending)
                            while delivery and delivery.receipt in receipts:
                                try:
                                    completions.acknowledge(delivery)
                                except BaseException:
                                    completions.release(delivery)
                                    raise
                                delivery = completions.take(show_wait, has_input=inputs.has_pending)
                            if waiting:
                                emit({"type": "tool_end", "id": wait_id, "name": "delegate_task_completion",
                                      "output": {"status": "received" if delivery else "resumed" if inputs.has_pending() else "settled",
                                        "delegation_id": delivery.event.get("delegation_id") if delivery else None,
                                        "process_id": delivery.event.get("session_id") if delivery else None}, "error": False})
                            if delivery is None:
                                prompt = inputs.take_pending() or inputs.finish()
                                if prompt is not None:
                                    continue
                                # Every native message is already committed. The result
                                # selects the final one for routing, without appending it twice.
                                inputs.completed()
                                emit({"type": "result", "text": final, "message_id": final_message_id})
                                break
                            prompt = delivery.text
                finally:
                    agent.close()
    except Exception as exc:
        emit({"type": "error", "message": f"{type(exc).__name__}: {exc}"})
        raise SystemExit(1) from exc


if __name__ == "__main__":
    main()
