"""Tests for FIFO arrival-order ToolRWLock and BaseAgent parallel tool scheduling."""
from __future__ import annotations

import threading
import time
from types import SimpleNamespace

import pytest

from src.base_agent import BaseAgent
from src.runtime_cancellation import CancellationRequested, CancellationSignal
from src.tool.base_tool import BaseTool
from src.tool.tool_call_protocol import ToolCallEnvelope
from src.tool.tool_rw_lock import ToolRWLock, resolve_tool_concurrency_mode
from src.tool.tool_tasks import tool_task_scope


def test_consecutive_reads_overlap_concurrently():
    lock = ToolRWLock()
    barrier = threading.Barrier(3, timeout=3)
    max_concurrent = 0
    current = 0
    guard = threading.Lock()

    def reader():
        nonlocal max_concurrent, current
        with lock.read():
            with guard:
                current += 1
                max_concurrent = max(max_concurrent, current)
            barrier.wait()
            time.sleep(0.02)
            with guard:
                current -= 1

    threads = [threading.Thread(target=reader) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5)
        assert not t.is_alive()
    assert max_concurrent == 3
    assert lock.active_readers == 0 and not lock.active_writer


def test_fifo_read_write_read_prevents_starvation_and_reordering():
    lock = ToolRWLock()
    order: list[str] = []
    read1_entered = threading.Event()
    release_read1 = threading.Event()
    write_entered = threading.Event()
    release_write = threading.Event()

    t_r1 = lock.reserve("read")
    t_w1 = lock.reserve("write")
    t_r2 = lock.reserve("read")

    def run_r1():
        lock.acquire_ticket(t_r1)
        try:
            order.append("r1_start")
            read1_entered.set()
            assert release_read1.wait(timeout=3)
            order.append("r1_end")
        finally:
            lock.release_ticket(t_r1)

    def run_w1():
        lock.acquire_ticket(t_w1)
        try:
            order.append("w1_start")
            write_entered.set()
            assert release_write.wait(timeout=3)
            order.append("w1_end")
        finally:
            lock.release_ticket(t_w1)

    def run_r2():
        lock.acquire_ticket(t_r2)
        try:
            order.append("r2_start")
            order.append("r2_end")
        finally:
            lock.release_ticket(t_r2)

    th1 = threading.Thread(target=run_r1)
    th2 = threading.Thread(target=run_w1)
    th3 = threading.Thread(target=run_r2)
    th1.start()
    assert read1_entered.wait(timeout=2)
    # Even if r2 reaches acquire before w1 finishes or starts, queued w1 MUST block r2.
    th3.start()
    th2.start()
    time.sleep(0.05)
    assert "r2_start" not in order
    assert "w1_start" not in order

    release_read1.set()
    assert write_entered.wait(timeout=2)
    time.sleep(0.05)
    assert "r2_start" not in order

    release_write.set()
    for th in (th1, th2, th3):
        th.join(timeout=3)
        assert not th.is_alive()

    assert order == ["r1_start", "r1_end", "w1_start", "w1_end", "r2_start", "r2_end"]


def test_cancel_while_queued_removes_waiter_and_unblocks_followers():
    lock = ToolRWLock()
    r1_entered = threading.Event()
    release_r1 = threading.Event()
    r2_done = threading.Event()
    w1_cancel = CancellationSignal()
    w1_outcome: list[str] = []

    t_r1 = lock.reserve("read")
    t_w1 = lock.reserve("write")
    t_r2 = lock.reserve("read")

    def run_r1():
        lock.acquire_ticket(t_r1)
        try:
            r1_entered.set()
            assert release_r1.wait(timeout=3)
        finally:
            lock.release_ticket(t_r1)

    def run_w1():
        try:
            lock.acquire_ticket(t_w1, cancel_event=w1_cancel)
            w1_outcome.append("ran")
            lock.release_ticket(t_w1)
        except CancellationRequested:
            w1_outcome.append("cancelled")

    def run_r2():
        lock.acquire_ticket(t_r2)
        try:
            r2_done.set()
        finally:
            lock.release_ticket(t_r2)

    th1 = threading.Thread(target=run_r1)
    th2 = threading.Thread(target=run_w1)
    th3 = threading.Thread(target=run_r2)
    th1.start()
    assert r1_entered.wait(timeout=2)
    th2.start()
    th3.start()
    time.sleep(0.05)
    assert not r2_done.is_set()

    # Cancel queued writer: w1 aborts without running AND r2 immediately runs alongside r1!
    w1_cancel.set()
    assert r2_done.wait(timeout=2)
    release_r1.set()
    for th in (th1, th2, th3):
        th.join(timeout=3)
    assert w1_outcome == ["cancelled"]
    assert lock.queued_count == 0


def test_cancel_mid_execution_holds_write_lock_until_work_finishes():
    lock = ToolRWLock()
    write_started = threading.Event()
    allow_write_finish = threading.Event()
    reader_started = threading.Event()
    write_cancel = threading.Event()
    timeline: list[str] = []

    def writer():
        with lock.write(cancel_event=write_cancel):
            timeline.append("write_start")
            write_started.set()
            assert allow_write_finish.wait(timeout=3)
            timeline.append("write_end")

    def reader():
        with lock.read():
            timeline.append("read_start")
            reader_started.set()

    tw = threading.Thread(target=writer)
    tr = threading.Thread(target=reader)
    tw.start()
    assert write_started.wait(timeout=2)
    tr.start()
    time.sleep(0.05)

    # Request cancellation while writer is already executing: lock MUST stay held!
    write_cancel.set()
    time.sleep(0.1)
    assert not reader_started.is_set()
    assert timeline == ["write_start"]

    allow_write_finish.set()
    assert reader_started.wait(timeout=2)
    tw.join(timeout=3)
    tr.join(timeout=3)
    assert timeline == ["write_start", "write_end", "read_start"]


def test_resolve_tool_concurrency_mode_precedence_and_defaults():
    def explicit_read():
        pass
    explicit_read.tool_concurrency_mode = "read"

    def explicit_write():
        pass
    explicit_write.tool_concurrency_mode = "write"
    explicit_write.read_only = True

    def attr_read_only():
        pass
    attr_read_only.read_only = True

    def attr_not_read_only():
        pass
    attr_not_read_only.read_only = False

    assert resolve_tool_concurrency_mode(explicit_read, "apply_patch") == "read"
    assert resolve_tool_concurrency_mode(explicit_write, "read_file") == "write"
    assert resolve_tool_concurrency_mode(attr_read_only, "custom_tool") == "read"
    assert resolve_tool_concurrency_mode(attr_not_read_only, "read_file") == "write"
    assert resolve_tool_concurrency_mode(None, "read_file") == "read"
    assert resolve_tool_concurrency_mode(None, "rg_search_text") == "read"
    assert resolve_tool_concurrency_mode(None, "list_knowledge") == "read"
    assert resolve_tool_concurrency_mode(None, "apply_patch") == "write"
    assert resolve_tool_concurrency_mode(None, "unknown_custom_tool") == "write"
    assert resolve_tool_concurrency_mode(None, "custom", declaration={"concurrency_mode": "read"}) == "read"


def test_base_agent_parallel_ordered_enforces_fifo_rw_order_and_overlaps_reads():
    owner = SimpleNamespace(
        _resolve_parallel_workers=lambda count: count,
        config={},
        function_map={},
        cancel_event=None,
        cancel_check=None,
    )
    events: list[str] = []
    ev_lock = threading.Lock()
    read_barrier = threading.Barrier(2, timeout=3)

    calls = [
        ToolCallEnvelope(name="read_file", call_id="c1", arguments={"id": "r1"}, arguments_json="{}", provider="test"),
        ToolCallEnvelope(name="rg_search_text", call_id="c2", arguments={"id": "r2"}, arguments_json="{}", provider="test"),
        ToolCallEnvelope(name="apply_patch", call_id="c3", arguments={"id": "w1"}, arguments_json="{}", provider="test"),
        ToolCallEnvelope(name="read_file", call_id="c4", arguments={"id": "r3"}, arguments_json="{}", provider="test"),
    ]

    def run_call(call: ToolCallEnvelope):
        tag = call.arguments["id"]
        with ev_lock:
            events.append(f"{tag}_start")
        if tag in {"r1", "r2"}:
            # Both leading reads MUST execute concurrently!
            read_barrier.wait()
            time.sleep(0.03)
        elif tag == "w1":
            time.sleep(0.04)
        with ev_lock:
            events.append(f"{tag}_end")
        return tag

    results = BaseAgent._execute_tasks_parallel_ordered(
        owner,
        calls,
        run_call,
        task_to_meta=lambda c: (c.name, c.call_id),
    )
    assert results == ["r1", "r2", "w1", "r3"]
    assert events.index("r1_end") < events.index("w1_start")
    assert events.index("r2_end") < events.index("w1_start")
    assert events.index("w1_end") < events.index("r3_start")


def test_cancelled_inflight_write_tool_holds_rw_lock_until_worker_exits():
    agent = SimpleNamespace(
        config={"toolExecutionTimeoutSec": 5},
        _resolve_parallel_workers=lambda count: count,
        cancel_event=None,
        cancel_check=None,
        tool_event_callback=None,
    )
    cancel_events: dict[str, threading.Event] = {}

    def begin_cancel(call_id):
        ev = threading.Event()
        cancel_events[call_id] = ev
        return ev

    agent._agentpark_begin_tool_call_cancellation = begin_cancel
    agent._agentpark_end_tool_call_cancellation = lambda call_id, ev: None

    write_started = threading.Event()
    write_release = threading.Event()
    timeline: list[str] = []

    with tool_task_scope(agent):
        tools = BaseTool(agent, prompt_overrides={})
        agent.tools = tools

        def slow_write():
            timeline.append("write_start")
            write_started.set()
            # Intentionally ignore cancellation for >0.5s so ToolTask.wait returns cancellation_failed
            assert write_release.wait(timeout=3)
            timeline.append("write_done")
            return {"status": "completed"}

        def fast_read():
            timeline.append("read_start")
            return {"status": "completed"}

        fast_read.read_only = True
        tools.register_external_tool({"type": "function", "function": {"name": "slow_write", "parameters": {"type": "object"}}}, slow_write)
        tools.register_external_tool({"type": "function", "function": {"name": "fast_read", "parameters": {"type": "object"}}}, fast_read)

        calls = [
            ToolCallEnvelope(name="slow_write", call_id="w_call", arguments={}, arguments_json="{}", provider="test"),
            ToolCallEnvelope(name="fast_read", call_id="r_call", arguments={}, arguments_json="{}", provider="test"),
        ]

        def trigger_cancel_then_release():
            assert write_started.wait(timeout=2)
            cancel_events["w_call"].set()
            # Wait longer than ToolTask.wait's 0.5s grace window so slow_write returns cancellation_failed
            # while still running in background; fast_read MUST STILL NOT have started!
            time.sleep(0.75)
            assert "read_start" not in timeline
            write_release.set()

        helper = threading.Thread(target=trigger_cancel_then_release)
        helper.start()
        results = BaseAgent._execute_tasks_parallel_ordered(
            agent,
            calls,
            tools.execute_tool_call,
            task_to_meta=lambda c: (c.name, c.call_id),
        )
        helper.join(timeout=3)

    assert results[0].status == "cancellation_failed"
    assert results[1].status == "completed"
    assert timeline == ["write_start", "write_done", "read_start"]
