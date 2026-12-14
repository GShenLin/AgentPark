"""Queue wakeups, session isolation and delivery claims at the native SDK boundary."""
import queue
import sys
import threading
from types import SimpleNamespace

import pytest

from src.harness.adapters.hermes_completion import CompletionInbox


@pytest.fixture
def inbox(monkeypatch):
    events = queue.Queue()
    state = {"live": False, "claimed": [], "acked": [], "released": [], "restored": False}
    def claim(event, consumer):
        if event.get("type") != "async_delegation":
            return ""
        state["claimed"].append(event["delegation_id"])
        return None if event.get("duplicate") else "claim"
    native = SimpleNamespace(
        restore_undelivered_completions=lambda inbox: state.update(restored=True),
        has_live_for_session=lambda **kw: state["live"] and kw["session_key"] == "parent",
        claim_event_delivery=claim,
        get_durable_delegation=lambda key: {"delivery_state": "delivered"},
        complete_completion_delivery=lambda key, claim: state["acked"].append(key) is None,
        release_event_delivery=lambda event, claim: state["released"].append(event["delegation_id"]))
    registry = SimpleNamespace(completion_queue=events, list_sessions=lambda **kw: [],
        get=lambda key: None, _drain_should_skip=lambda key: False)
    monkeypatch.setitem(sys.modules, "tools", SimpleNamespace(async_delegation=native))
    monkeypatch.setitem(sys.modules, "tools.process_registry", SimpleNamespace(process_registry=registry))
    monkeypatch.setitem(sys.modules, "tools.process_registry_notifications",
        SimpleNamespace(format_process_notification=lambda event: "result:" + event.get("delegation_id", event.get("session_id"))))
    db = SimpleNamespace(resolve_resume_session_id=lambda key: "parent" if key == "compressed" else key)
    return CompletionInbox(db, "parent"), events, state


def event(key="parent", ident="one", **extra):
    return {"type": "async_delegation", "session_key": key, "delegation_id": ident, **extra}


def test_user_input_resumes_parent_while_children_still_run(inbox):
    consumer, events, state = inbox
    state["live"] = True
    pending = threading.Event()
    assert consumer.take(pending.set, has_input=pending.is_set) is None
    assert pending.is_set()
    assert state["live"] is True
    assert not state["claimed"]


def test_owned_recovered_completion_requires_explicit_ack(inbox):
    consumer, events, state = inbox
    events.put(event(restored=True))
    delivery = consumer.take(lambda: None)
    assert state["restored"]
    assert delivery.text == "result:one"
    assert not state["acked"]
    consumer.acknowledge(delivery)
    assert state["acked"] == ["one"]


def test_foreign_sessions_are_never_claimed_or_lost(inbox):
    consumer, events, state = inbox
    foreign = event("foreign")
    events.put(foreign)
    events.put(event("compressed", ident="ours"))
    assert consumer.take(lambda: None).receipt == "ours"
    assert state["claimed"] == ["ours"]
    assert events.get_nowait() == foreign


def test_queue_arrival_wakes_waiting_parent(inbox):
    consumer, events, state = inbox
    state["live"] = True
    waiting = threading.Event()
    def child():
        assert waiting.wait(1)
        events.put(event())
        state["live"] = False
    thread = threading.Thread(target=child)
    thread.start()
    delivery = consumer.take(waiting.set)
    thread.join(1)
    assert not thread.is_alive()
    assert delivery.receipt == "one"


def test_final_publication_race_is_drained(inbox):
    consumer, events, state = inbox
    def live():
        events.put(event())
        return False
    consumer.live = live
    assert consumer.take(lambda: None).receipt == "one"


def test_wait_preserves_foreign_work_until_our_child_completes(inbox):
    consumer, events, state = inbox
    state["live"] = True
    events.put(event("foreign"))
    waiting = threading.Event()

    def child():
        assert waiting.wait(1)
        events.put(event(ident="ours"))
        state["live"] = False

    thread = threading.Thread(target=child)
    thread.start()
    try:
        assert consumer.take(waiting.set).receipt == "ours"
    finally:
        thread.join(1)
    assert not thread.is_alive()
    assert state["claimed"] == ["ours"]
    assert events.get_nowait()["session_key"] == "foreign"


def test_duplicate_and_ack_failure(inbox):
    consumer, events, state = inbox
    events.put(event(duplicate=True))
    assert consumer.take(lambda: None) is None
    events.put(event())
    delivery = consumer.take(lambda: None)
    consumer.native.complete_completion_delivery = lambda *args: False
    with pytest.raises(RuntimeError, match="acknowledgement"):
        consumer.acknowledge(delivery)


def test_batch_failure_notice_has_no_durable_receipt(inbox):
    consumer, events, state = inbox
    events.put(event(task_failure_notice=True))
    assert consumer.take(lambda: None).receipt is None


def test_durable_replay_failure_is_not_an_empty_inbox(inbox):
    consumer, events, state = inbox
    def fail(inbox):
        raise OSError("ledger unavailable")
    consumer.native.restore_undelivered_completions = fail
    with pytest.raises(OSError, match="ledger unavailable"):
        CompletionInbox(consumer.db, "parent")


def test_process_completion_is_owned_receipted_and_requeued_on_failure(inbox):
    consumer, events, state = inbox
    completed = {"type": "completion", "session_id": "proc-one", "owner_task_id": "parent",
                 "started_at": 123.0, "exit_code": 0}
    events.put(completed)
    delivery = consumer.take(lambda: None)
    assert delivery.receipt == "process:proc-one:123.0"
    assert not delivery.claim
    consumer.release(delivery)
    assert events.get_nowait() == completed


def test_process_container_does_not_grant_parent_ownership(inbox):
    consumer, events, state = inbox
    event = {"type": "completion", "session_id": "child-proc", "owner_task_id": "sa-child",
             "session_key": "parent", "started_at": 123.0}
    events.put(event)
    assert consumer.take(lambda: None) is None
    assert events.get_nowait() == event


def test_notify_process_liveness_and_inline_consumption(inbox):
    consumer, events, state = inbox
    finished = threading.Event()
    process = SimpleNamespace(notify_on_complete=True, _completion_event=finished)
    consumer.registry.list_sessions = lambda **kw: [{"session_id": "proc"}]
    consumer.registry.get = lambda key: process
    assert consumer.live()
    finished.set()
    assert not consumer.live()
    events.put({"type": "completion", "session_id": "proc", "owner_task_id": "parent"})
    consumer.registry._drain_should_skip = lambda key: True
    assert consumer.take(lambda: None) is None


def test_watch_waits_for_trigger_and_unknown_owned_event_fails(inbox):
    consumer, events, state = inbox
    consumer.registry.list_sessions = lambda **kw: [{"session_id": "watch", "watch_patterns": ["READY"]}]
    consumer.registry.get = lambda key: SimpleNamespace(notify_on_complete=False)
    consumer.registry.is_session_waiting = lambda key: True
    assert consumer.live()
    consumer.registry.is_session_waiting = lambda key: False
    assert not consumer.live()
    with pytest.raises(ValueError, match="Unsupported Hermes"):
        consumer.owns({"type": "unknown", "owner_task_id": "parent"})
