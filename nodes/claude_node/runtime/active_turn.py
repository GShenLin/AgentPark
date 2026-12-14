"""Serialize SDK input, interruption and terminal results in one async owner."""
import asyncio

from claude_agent_sdk import ResultMessage
from src.harness.user_inputs import take_user_inputs
from src.runtime_cancellation import CancellationRequested, is_cancel_requested
from .background_tasks import ClaudeBackgroundTasks


async def run_active_turn(session, text, *, event_handler=None, cancel_source=None, consume_user_inputs=None):
    cancelled = False
    redirecting = False
    pending = []
    result_message = None
    tasks = ClaudeBackgroundTasks()
    settled = False
    stream = session.client.receive_messages()
    reading = None
    try:
        await session.client.query(text)
        while True:
            if not cancelled and is_cancel_requested(cancel_source):
                cancelled = True
                await session.client.interrupt()
            if not cancelled:
                pending.extend(take_user_inputs(consume_user_inputs))
                if pending and not redirecting:
                    if result_message is not None:
                        # An idle parent still owns its live native children.
                        # There is no outstanding parent result to interrupt.
                        await session.client.query("\n\n".join(pending))
                        pending.clear()
                        result_message = None
                        continue
                    # Keep consuming until the old ResultMessage confirms the
                    # interrupt. Only then submit the correction in this session.
                    await session.client.interrupt()
                    redirecting = True
            if reading is None:
                reading = asyncio.create_task(anext(stream))
            ready, _ = await asyncio.wait({reading}, timeout=0.05)
            if not ready:
                continue
            try:
                message = reading.result()
            except StopAsyncIteration:
                break
            finally:
                reading = None
            expected_interrupt = (redirecting and isinstance(message, ResultMessage)
                and message.terminal_reason in {"aborted_streaming", "aborted_tools"})
            if callable(event_handler):
                event_handler(message)
            tasks.handle(message, interrupted=redirecting or cancelled)
            if not isinstance(message, ResultMessage):
                continue
            result_message = message
            if message.session_id:
                session.session_id = message.session_id
            if cancelled:
                break
            if message.is_error and not expected_interrupt:
                break
            pending.extend(take_user_inputs(consume_user_inputs))
            if pending:
                await session.client.query("\n\n".join(pending))
                pending.clear()
                redirecting = False
                result_message = None
                continue
            if not tasks.active:
                settled = True
                break
    finally:
        if reading is not None:
            reading.cancel()
            await asyncio.gather(reading, return_exceptions=True)
        await stream.aclose()
    if cancelled:
        raise CancellationRequested("Operation cancelled.")
    if result_message is None:
        raise RuntimeError("Claude Agent SDK ended without a ResultMessage.")
    if result_message.is_error:
        details = list(result_message.errors or [])
        if result_message.result:
            details.append(result_message.result)
        raise RuntimeError("\n".join(details) or f"Claude turn failed: {result_message.subtype}")
    if tasks.active:
        raise RuntimeError("Claude stream ended with unfinished background tasks: " + ", ".join(sorted(tasks.active)))
    if not settled:
        raise RuntimeError("Claude stream ended before its background continuation result.")
    return str(result_message.result or "")
