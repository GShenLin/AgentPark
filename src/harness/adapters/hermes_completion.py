"""Hermes-native completion ownership and durable delivery inside a node request.

Executed by Hermes's interpreter. A parent text response is not request completion
while its delegated work remains live. The queue is the wakeup source; the native
registry is the authority for liveness and its ledger owns delivery claims.
"""
from __future__ import annotations

from dataclasses import dataclass
import queue


@dataclass(frozen=True)
class Delivery:
    event: dict
    claim: str
    text: str

    @property
    def receipt(self) -> str | None:
        if self.event.get("type") == "completion":
            return f"process:{self.event['session_id']}:{self.event['started_at']}"
        if self.event.get("type") != "async_delegation":
            return None
        if self.event.get("task_failure_notice"):
            return None
        return self.event["delegation_id"]


class CompletionInbox:
    def __init__(self, session_db, session_id: str):
        from tools import async_delegation
        from tools.process_registry import process_registry
        from tools.process_registry_notifications import format_process_notification

        self.native = async_delegation
        self.registry = process_registry
        self.format = format_process_notification
        self.db = session_db
        self.sessions = {session_id}
        self.current_session = session_id
        # Use the native durable API directly: ProcessRegistry's convenience
        # restore catches errors and would turn a failed replay into an empty inbox.
        self.native.restore_undelivered_completions(self.registry.completion_queue)

    def bind(self, session_id: str) -> None:
        self.sessions.add(session_id)
        self.current_session = session_id

    def owns(self, event: dict) -> bool:
        if event.get("type") == "async_delegation":
            key = event.get("session_key")
        else:
            # Native process task_id may be a shared container. Only the raw
            # spawning owner may consume its output; never adopt child output.
            key = event.get("owner_task_id")
        owned = bool(key) and (key in self.sessions or self.db.resolve_resume_session_id(key) == self.current_session)
        if owned and event.get("type") not in {"async_delegation", "completion", "heartbeat", "watch_match",
                "watch_disabled", "watch_overflow_tripped", "watch_overflow_released"}:
            raise ValueError("Unsupported Hermes completion event: " + str(event.get("type")))
        return owned

    def live(self) -> bool:
        for key in self.sessions:
            if self.native.has_live_for_session(session_key=key, parent_session_id=key):
                return True
            for row in self.registry.list_sessions(task_id=key):
                process = self.registry.get(row["session_id"])
                if (process is not None and process.notify_on_complete
                        and not process._completion_event.is_set()):
                    return True
                if row.get("watch_patterns") and self.registry.is_session_waiting(row["session_id"]):
                    return True
        return False

    def take(self, on_wait, *, has_input=lambda: False) -> Delivery | None:
        # A runner owns one parent conversation. Preserve foreign/child events for
        # their consumers without repeatedly re-reading them or claiming them.
        deferred = []
        inbox = self.registry.completion_queue
        try:
            while True:
                if has_input():
                    return None
                try:
                    event = inbox.get_nowait()
                except queue.Empty:
                    if not self.live():
                        # Publication precedes the native terminal-state change.
                        # Read again after observing no live work to close that race.
                        try:
                            event = inbox.get_nowait()
                        except queue.Empty:
                            return None
                    else:
                        on_wait()
                        try:
                            event = inbox.get(timeout=0.25)
                        except queue.Empty:
                            continue
                if not self.owns(event):
                    deferred.append(event)
                    continue
                if (event.get("type") == "completion"
                        and self.registry._drain_should_skip(event["session_id"])):
                    continue  # Already returned inline by the native process tool.
                on_wait()
                claim = self.native.claim_event_delivery(event, "agentpark")
                if claim is None:
                    row = self.native.get_durable_delegation(event["delegation_id"])
                    if row and row["delivery_state"] == "delivered":
                        continue
                    raise RuntimeError("Hermes completion is already claimed: " + event["delegation_id"])
                try:
                    text = self.format(event)
                    if not isinstance(text, str) or not text:
                        raise ValueError("Hermes completion must have a non-empty notification text.")
                    return Delivery(event, claim, text)
                except BaseException:
                    self.release(Delivery(event, claim, ""))
                    raise
        finally:
            for event in deferred:
                inbox.put(event)

    def acknowledge(self, delivery: Delivery) -> None:
        if delivery.claim and not self.native.complete_completion_delivery(
                delivery.event["delegation_id"], delivery.claim):
            raise RuntimeError("Hermes completion acknowledgement failed: " + delivery.event["delegation_id"])

    def release(self, delivery: Delivery) -> None:
        if delivery.claim:
            self.native.release_event_delivery(delivery.event, delivery.claim)
        else:
            self.registry.completion_queue.put(delivery.event)
