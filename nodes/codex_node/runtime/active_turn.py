"""Own root-turn streaming, native steering and background continuations."""
import queue

from src.harness.user_inputs import take_user_inputs
from src.runtime_cancellation import CancellationRequested, raise_if_cancel_requested
from .turn_collector import CodexTurnCollector


def run_active_turn(client, thread_id, text, *, error_type, event_handler, cancel_source, consume_user_inputs):
    result = client.request("turn/start", {"threadId": thread_id, "input": [{"type": "text", "text": text}]}, timeout=30.0)
    turn = result.get("turn")
    turn_id = turn.get("id") if isinstance(turn, dict) else None
    if not isinstance(turn_id, str) or not turn_id:
        raise error_type("Codex app-server did not return a turn id.")
    collector = CodexTurnCollector(thread_id, turn_id, error_type)
    interrupted = False
    pending = []
    refused_turn = None

    def poll():
        nonlocal refused_turn
        pending.extend(take_user_inputs(consume_user_inputs))
        if not pending:
            return
        if collector.active_turn is None:
            collector.start_user_turn(client, "\n\n".join(pending))
            pending.clear()
            return
        expected = collector.active_turn
        if expected == refused_turn:
            return
        try:
            response = client.request("turn/steer", {"threadId": thread_id, "expectedTurnId": expected,
                "input": [{"type": "text", "text": "\n\n".join(pending)}]}, timeout=30.0)
        except error_type as exc:
            # Only a typed invalid-request refusal can be a settlement race.
            # Verify the native thread before retaining input for its next turn.
            if not isinstance(exc.rpc_error, dict) or exc.rpc_error.get("code") != -32600:
                raise
            thread = client.read_thread(thread_id)
            turns = thread.get("turns")
            if not isinstance(turns, list) or not any(
                    item.get("id") == expected and item.get("status") == "completed" for item in turns):
                raise
            refused_turn = expected
        else:
            if response.get("turnId") != expected:
                raise error_type("Codex steer acknowledged a different turn.")
            pending.clear()

    while True:
        try:
            raise_if_cancel_requested(cancel_source)
        except CancellationRequested:
            if not interrupted:
                collector.interrupt(client)
                interrupted = True
                if collector.active_turn is None:
                    raise CancellationRequested("Codex background work cancelled.")
        client._raise_if_exited()
        if not interrupted:
            poll()
        try:
            event = client._notifications.get(timeout=0.1)
        except queue.Empty:
            continue
        if not isinstance(event, dict) or not collector.accepts(event):
            continue
        if callable(event_handler):
            event_handler(event)
        final_text = collector.handle(event, interrupted=interrupted)
        if final_text is not None:
            pending.extend(take_user_inputs(consume_user_inputs))
            if not pending:
                return final_text
            collector.start_user_turn(client, "\n\n".join(pending))
            pending.clear()
        collector.resume_ready(client)
