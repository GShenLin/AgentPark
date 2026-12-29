"""Own root-turn streaming, native steering, active-turn takeover, and background continuations."""
from __future__ import annotations

import queue
from typing import Any

from src.harness.user_inputs import take_user_inputs
from src.runtime_cancellation import CancellationRequested, raise_if_cancel_requested
from .dynamic_tools import cancel_completed_dynamic_tool, clear_active_turn_tools, sync_active_turn_scope
from .turn_collector import CodexTurnCollector
from .turn_controls import ActiveTurnHandle, TurnHandleExpiredError

_ALLOWED_TURN_OVERRIDE_KEYS = ("model", "effort", "serviceTier", "summary")


def find_in_progress_turn(thread: object) -> dict[str, Any] | None:
    """Return the latest in-progress turn from a Codex thread snapshot, if any."""
    if not isinstance(thread, dict):
        return None
    turns = thread.get("turns")
    if not isinstance(turns, list):
        return None
    for turn in reversed(turns):
        if isinstance(turn, dict) and turn.get("status") == "inProgress":
            turn_id = turn.get("id")
            if isinstance(turn_id, str) and turn_id.strip():
                return turn
    return None


def _completed_turn_text(turn: dict[str, Any]) -> str:
    items = turn.get("items")
    if not isinstance(items, list):
        return ""
    for item in reversed(items):
        if isinstance(item, dict) and item.get("type") == "agentMessage":
            text = str(item.get("text") or "")
            if text:
                return text
    return ""


def _last_completed_turn_text(thread: object) -> str:
    if not isinstance(thread, dict):
        return ""
    turns = thread.get("turns")
    if not isinstance(turns, list):
        return ""
    for turn in reversed(turns):
        if isinstance(turn, dict) and turn.get("status") == "completed":
            text = _completed_turn_text(turn)
            if text:
                return text
    return ""


def verify_disconnected_turn(thread: object, turn_id: str) -> dict[str, Any]:
    """Classify a turn's persisted state after disconnect or process exit without re-executing it."""
    target_id = str(turn_id or "").strip()
    if not isinstance(thread, dict) or not target_id:
        return {
            "turn_id": target_id,
            "status": "unknown_unverified",
            "safe_to_retry": False,
            "reason": "Thread snapshot unavailable after disconnect; manual verification required.",
        }
    turns = thread.get("turns")
    if not isinstance(turns, list):
        return {
            "turn_id": target_id,
            "status": "unknown_unverified",
            "safe_to_retry": False,
            "reason": "Thread snapshot omitted turn history; manual verification required.",
        }
    for turn in reversed(turns):
        if not isinstance(turn, dict) or str(turn.get("id") or "").strip() != target_id:
            continue
        status = str(turn.get("status") or "").strip()
        if status in {"completed", "failed", "interrupted"}:
            return {
                "turn_id": target_id,
                "status": status,
                "safe_to_retry": False,
                "error": turn.get("error"),
            }
        if status == "inProgress":
            return {
                "turn_id": target_id,
                "status": "in_progress",
                "safe_to_retry": False,
                "reason": "Turn is still marked inProgress; check whether the executor process exited.",
            }
    return {
        "turn_id": target_id,
        "status": "unknown_unverified",
        "safe_to_retry": False,
        "reason": "Target turn was not confirmed in persisted history; do not replay non-idempotent work automatically.",
    }


_TERMINAL_ITEM_STATUSES = frozenset({"completed", "failed", "interrupted", "declined", "cancelled"})


class CodexRestartVerificationError(RuntimeError):
    """Raised when Codex restart recovery cannot prove safe completion; preserves checkpoint evidence."""

    preserve_restart_checkpoint = True

    def __init__(self, message: str, *, evidence: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.evidence = dict(evidence or {})


def _is_item_finished(item: dict[str, Any]) -> bool:
    if item.get("completedAtMs") is not None:
        return True
    status = str(item.get("status") or "").strip()
    return status in _TERMINAL_ITEM_STATUSES


def reconcile_restart_recovery(
    thread: object,
    *,
    target_turn_id: str = "",
    expected_thread_id: str = "",
    error_type: type[Exception] = CodexRestartVerificationError,
) -> str:
    """Verify an exact Codex turn after restart; never settle using another turn's answer."""
    resolved_turn_id = str(target_turn_id or "").strip()
    actual_thread_id = str(thread.get("id") or "").strip() if isinstance(thread, dict) else ""
    expected_tid = str(expected_thread_id or "").strip()

    def _raise(msg: str, *, status: str) -> None:
        evidence = {
            "expected_thread_id": expected_tid,
            "actual_thread_id": actual_thread_id,
            "target_turn_id": resolved_turn_id,
            "status": status,
        }
        if issubclass(error_type, CodexRestartVerificationError):
            raise error_type(msg, evidence=evidence)
        raise error_type(msg)

    if expected_tid and expected_tid != actual_thread_id:
        _raise(
            f"Codex restart recovery thread mismatch ({actual_thread_id!r} != {expected_tid!r}); refusing automatic settlement.",
            status="thread_mismatch",
        )
    if not resolved_turn_id:
        _raise(
            "Codex restart recovery has no persisted native turn_id to verify; refusing automatic settlement or replay.",
            status="missing_turn_id",
        )
    report = verify_disconnected_turn(thread, resolved_turn_id)
    if report["status"] != "completed":
        _raise(
            f"Codex restart recovery requires verification and refused automatic replay "
            f"(turn_id={resolved_turn_id}, status={report['status']}).",
            status=str(report["status"]),
        )
    turns = thread.get("turns") if isinstance(thread, dict) else None
    matched = next(
        (t for t in (turns or []) if isinstance(t, dict) and str(t.get("id") or "").strip() == resolved_turn_id),
        None,
    )
    if matched is None:
        _raise(
            f"Codex restart recovery could not locate exact turn {resolved_turn_id!r}.",
            status="unknown_unverified",
        )
    text = _completed_turn_text(matched)
    if not text:
        _raise(
            f"Codex restart recovery found completed turn {resolved_turn_id!r} with no assistant text; "
            "refusing to substitute another turn's response.",
            status="completed_empty",
        )
    return text


def _build_turn_start_params(
    thread_id: str, text: str, turn_overrides: dict[str, Any] | None = None
) -> dict[str, Any]:
    params: dict[str, Any] = {"threadId": thread_id, "input": [{"type": "text", "text": text}]}
    if isinstance(turn_overrides, dict):
        for key in _ALLOWED_TURN_OVERRIDE_KEYS:
            val = turn_overrides.get(key)
            if isinstance(val, str) and val.strip():
                params[key] = val.strip()
    return params


def run_active_turn(
    client, thread_id, text, *, error_type, event_handler, cancel_source, consume_user_inputs,
    on_turn_started=None, turn_overrides=None, on_handle_changed=None,
):
    sync_active_turn_scope(client, thread_id, None)
    try:
        result = client.request("turn/start", _build_turn_start_params(thread_id, text, turn_overrides), timeout=30.0)
        turn = result.get("turn")
        turn_id = turn.get("id") if isinstance(turn, dict) else None
        if not isinstance(turn_id, str) or not turn_id:
            raise error_type("Codex app-server did not return a turn id.")
        if callable(on_turn_started):
            on_turn_started(turn_id)
        collector = CodexTurnCollector(thread_id, turn_id, error_type)
        return _drive_turn_loop(
            client, thread_id, collector, initial_pending=[], event_handler=event_handler,
            cancel_source=cancel_source, consume_user_inputs=consume_user_inputs,
            error_type=error_type, on_turn_started=on_turn_started, on_handle_changed=on_handle_changed,
        )
    except BaseException:
        clear_active_turn_tools(client)
        raise


def reattach_active_turn(
    client, thread_id, thread_snapshot, *, text="", error_type, event_handler, cancel_source,
    consume_user_inputs, on_turn_started=None, turn_overrides=None, on_handle_changed=None,
):
    """Reattach to an already-running turn from a resume snapshot without issuing a duplicate turn/start."""
    in_progress = find_in_progress_turn(thread_snapshot)
    if in_progress is None:
        if str(text or "").strip():
            return run_active_turn(
                client, thread_id, text, error_type=error_type, event_handler=event_handler,
                cancel_source=cancel_source, consume_user_inputs=consume_user_inputs,
                on_turn_started=on_turn_started, turn_overrides=turn_overrides,
                on_handle_changed=on_handle_changed,
            )
        return _last_completed_turn_text(thread_snapshot)

    turn_id = str(in_progress["id"]).strip()
    root_turn_id = str(in_progress.get("rootTurnId") or turn_id).strip() or turn_id
    collector = CodexTurnCollector(thread_id, root_turn_id, error_type)
    collector.turns.add(turn_id)
    collector.active_turn = turn_id

    for item in in_progress.get("items") or []:
        if not isinstance(item, dict) or _is_item_finished(item):
            continue
        if str(item.get("type") or "").strip() == "agentMessage" and isinstance(item.get("text"), str):
            collector.text = item["text"]
        if callable(event_handler):
            event_handler({"method": "item/started", "params": {"threadId": thread_id, "turnId": turn_id, "item": item}})

    initial_pending = [str(text)] if str(text or "").strip() else []
    return _drive_turn_loop(
        client, thread_id, collector, initial_pending=initial_pending, event_handler=event_handler,
        cancel_source=cancel_source, consume_user_inputs=consume_user_inputs, error_type=error_type,
        on_turn_started=on_turn_started, on_handle_changed=on_handle_changed,
    )


def _drive_turn_loop(
    client, thread_id, collector: CodexTurnCollector, *, initial_pending: list[str], event_handler,
    cancel_source, consume_user_inputs, error_type, on_turn_started=None, on_handle_changed=None,
):
    interrupted = False
    pending = list(initial_pending)
    refused_turn = None
    current_handle: ActiveTurnHandle | None = None

    def _switch_handle(turn_id: str | None, reason: str) -> ActiveTurnHandle | None:
        nonlocal current_handle
        tid = str(turn_id or "").strip()
        if current_handle is not None and (not tid or current_handle.turn_id != tid):
            current_handle.expire(reason)
            current_handle = None
        if tid and (current_handle is None or current_handle.is_expired):
            current_handle = ActiveTurnHandle(thread_id, tid)
            if callable(on_handle_changed):
                on_handle_changed(current_handle)
        elif not tid and callable(on_handle_changed):
            on_handle_changed(None)
        return current_handle

    def _notify_turn_bound(turn_id: str | None) -> None:
        tid = str(turn_id or "").strip()
        if tid and callable(on_turn_started):
            on_turn_started(tid)

    def poll():
        nonlocal refused_turn
        pending.extend(take_user_inputs(consume_user_inputs))
        if not pending:
            return
        if collector.active_turn is None:
            collector.start_user_turn(client, "\n\n".join(pending))
            _switch_handle(collector.active_turn, "new_user_turn")
            _notify_turn_bound(collector.active_turn)
            pending.clear()
            return
        expected = collector.active_turn
        if expected == refused_turn:
            return
        handle = current_handle
        if handle is None or handle.turn_id != expected or handle.is_expired:
            return
        try:
            handle.steer(client, "\n\n".join(pending), timeout=30.0, error_type=error_type)
        except TurnHandleExpiredError:
            refused_turn = expected
        except error_type as exc:
            # Only a typed invalid-request refusal can be a settlement race.
            # Verify the native thread before retaining input for its next turn.
            if not isinstance(exc.rpc_error, dict) or exc.rpc_error.get("code") != -32600:
                raise
            thread = client.read_thread(thread_id)
            turns = thread.get("turns")
            if not isinstance(turns, list) or not any(
                item.get("id") == expected and item.get("status") == "completed" for item in turns
            ):
                raise
            handle.expire("completed_race")
            refused_turn = expected
        else:
            _notify_turn_bound(expected)
            pending.clear()

    _switch_handle(collector.active_turn, "initial_turn")
    sync_active_turn_scope(client, thread_id, collector.turns)
    try:
        while True:
            try:
                raise_if_cancel_requested(cancel_source)
            except CancellationRequested:
                if not interrupted:
                    _switch_handle(None, "cancelled")
                    collector.interrupt(client)
                    interrupted = True
                    if collector.active_turn is None:
                        raise CancellationRequested("Codex background work cancelled.")
            client._raise_if_exited()
            if not interrupted:
                poll()
                sync_active_turn_scope(client, thread_id, collector.turns)
            try:
                event = client._notifications.get(timeout=0.1)
            except queue.Empty:
                continue
            prev_active = collector.active_turn
            if not isinstance(event, dict) or not collector.accepts(event):
                continue
            if collector.active_turn != prev_active:
                _switch_handle(collector.active_turn, "goal_continuation")
                _notify_turn_bound(collector.active_turn)
            sync_active_turn_scope(client, thread_id, collector.turns)
            cancel_completed_dynamic_tool(client, event)
            if callable(event_handler):
                event_handler(event)
            final_text = collector.handle(event, interrupted=interrupted)
            if event.get("method") == "turn/completed":
                _switch_handle(None, "turn_completed")
                cancel_all = getattr(client, "cancel_all_dynamic_tool_calls", None)
                if callable(cancel_all):
                    cancel_all()
            if final_text is not None:
                pending.extend(take_user_inputs(consume_user_inputs))
                if not pending:
                    return final_text
                collector.start_user_turn(client, "\n\n".join(pending))
                _switch_handle(collector.active_turn, "follow_up_user_turn")
                sync_active_turn_scope(client, thread_id, collector.turns)
                _notify_turn_bound(collector.active_turn)
                pending.clear()
            prev_active = collector.active_turn
            collector.resume_ready(client)
            if collector.active_turn and collector.active_turn != prev_active:
                _switch_handle(collector.active_turn, "subagent_continuation")
                sync_active_turn_scope(client, thread_id, collector.turns)
                _notify_turn_bound(collector.active_turn)
    finally:
        _switch_handle(None, "turn_loop_exit")
        clear_active_turn_tools(client)


__all__ = [
    "CodexRestartVerificationError",
    "find_in_progress_turn",
    "reattach_active_turn",
    "reconcile_restart_recovery",
    "run_active_turn",
    "verify_disconnected_turn",
]
