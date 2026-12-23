"""Offline regression tests for exclusive controller deduplication and unread/sync-blocked task lifecycle."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import threading
import time
from types import SimpleNamespace

from functions.computer_use_tools import start_desktop_task as real_start_desktop_task
from src.runtime_cancellation import cancel_source_from_agent, raise_if_cancel_requested
from src.tool.base_tool import BaseTool
from src.tool.tool_tasks import runtime_tool_tasks_snapshot, tool_task_scope
from src.tool_contracts import report_tool_progress
from tests.test_tool_task_context_compaction import (
    _build_agent,
    _checkpoint,
    _extract_runtime_tool_tasks_payloads,
    _resp_call,
    _resp_text,
)


def test_real_start_desktop_task_declares_exclusive_key():
    assert getattr(real_start_desktop_task, "tool_exclusive_key", None) == "start_desktop_task"


def test_duplicate_exclusive_start_after_compaction_is_blocked_without_cancelling_original():
    """Exact sequence: start -> compact(falsely claims no task) -> second start(new call_id) -> compact -> text."""
    agent = _build_agent(responses_api=True, tool_calls_limit=1)
    release = threading.Event()
    started_count = 0
    started_lock = threading.Lock()

    def fake_exclusive_controller(agent=None):
        nonlocal started_count
        with started_lock:
            started_count += 1
        report_tool_progress({"state": "controlling"}, request_report=True)
        source = cancel_source_from_agent(agent)
        while not release.is_set():
            raise_if_cancel_requested(source)
            time.sleep(0.01)
        return json.dumps({"status": "success", "summary": "completed cleanly"}, ensure_ascii=False)

    fake_exclusive_controller.tool_exclusive_key = "start_desktop_task"
    fake_exclusive_controller.tool_cooperative_cancellation = True
    agent.tools.function_map["start_desktop_task"] = fake_exclusive_controller

    with tool_task_scope(agent):
        try:
            requests: list[dict] = []
            responses = iter([
                _resp_call("r1", "call-start-1", "start_desktop_task", {}),
                _resp_call("r2", "call-compact-1", "compact_tool_context", {
                    "action": "replace",
                    "reason": "Compact start receipt.",
                    "summary": _checkpoint("No controller is running.", "Start controller."),
                }),
                _resp_call("r3", "call-start-2", "start_desktop_task", {}),
                _resp_call("r4", "call-compact-2", "compact_tool_context", {
                    "action": "replace",
                    "reason": "Compact duplicate attempt.",
                    "summary": _checkpoint("Duplicate start blocked.", "Finish turn."),
                }),
                _resp_text("r5", "kept original controller"),
            ])

            def fake_post(**kwargs):
                requests.append(json.loads(kwargs["payload_json"]))
                return next(responses)

            agent._post_json_with_retry = fake_post
            agent._stream_responses_with_retry = fake_post

            out = agent._send_via_responses(messages=list(agent.messages), active_tools=[], run_tools=True, reasoning_effort="")
            assert out == "kept original controller"
            assert len(requests) == 5
            assert started_count == 1

            active_counts = []
            for req in requests:
                snaps = _extract_runtime_tool_tasks_payloads(req["input"])
                active_counts.append(len(snaps[0]["active_tasks"]) if snaps else 0)
            assert active_counts == [0, 1, 1, 1, 1]

            # Second start received explicit non-restarted conflict pointing at the real running task.
            dup_outputs = [
                json.loads(item["output"])
                for item in requests[3]["input"]
                if isinstance(item, dict) and item.get("type") == "function_call_output" and item.get("call_id") == "call-start-2"
            ]
            assert len(dup_outputs) == 1
            real_task_id = dup_outputs[0]["existing_task_id"]
            assert dup_outputs[0]["status"] == "blocked"
            assert dup_outputs[0]["reason"] == "already_running"
            assert dup_outputs[0]["restarted"] is False
            assert dup_outputs[0]["duplicate_blocked"] is True
            assert dup_outputs[0]["existing_task"]["task_id"] == real_task_id
            assert dup_outputs[0]["existing_task"]["cancel_requested"] is False

            # Original handle was NOT cancelled and remains readable, waitable, and explicitly stoppable.
            read_res = agent.tools.execute_tool_result("read_tool_task", {"task_id": real_task_id})
            assert read_res.status == "running"
            assert read_res.result["cancel_requested"] is False
            wait_res = agent.tools.execute_tool_result("wait_tool_task", {"task_id": real_task_id, "wait_seconds": 0.05})
            assert wait_res.status == "running"
            assert wait_res.result["cancel_requested"] is False

            stopped = agent.tools.execute_tool_result("stop_tool_task", {"task_id": real_task_id})
            assert stopped.status == "stopped"
        finally:
            release.set()

        # After true terminal state, starting a new exclusive task succeeds cleanly.
        restarted = agent.tools.execute_tool_result("start_desktop_task", {})
        assert restarted.status == "completed"
        assert started_count == 2


def test_concurrent_dual_exclusive_starts_admit_only_one_while_parallel_normal_tools_remain_concurrent():
    """Two concurrent exclusive starts serialize atomically; ordinary same-name tools still execute in parallel."""
    agent = SimpleNamespace(config={"toolExecutionTimeoutSec": 0.2})
    release_exclusive = threading.Event()
    exclusive_starts = []
    exclusive_lock = threading.Lock()
    parallel_barrier = threading.Barrier(2)

    def exclusive_worker():
        with exclusive_lock:
            exclusive_starts.append(1)
        report_tool_progress({"state": "controlling"}, request_report=True)
        release_exclusive.wait(timeout=5)
        return json.dumps({"status": "completed"})

    exclusive_worker.tool_exclusive_key = "exclusive_controller"

    def parallel_worker():
        parallel_barrier.wait(timeout=3)
        return json.dumps({"status": "success", "ok": True})

    with tool_task_scope(agent):
        tools = BaseTool(agent)
        tools.function_map["exclusive_controller"] = exclusive_worker
        tools.function_map["parallel_query"] = parallel_worker

        try:
            start_gate = threading.Barrier(2)

            def invoke_exclusive():
                start_gate.wait(timeout=3)
                return tools.execute_tool_result("exclusive_controller", {})

            with ThreadPoolExecutor(max_workers=2) as pool:
                f1 = pool.submit(invoke_exclusive)
                f2 = pool.submit(invoke_exclusive)
                r1, r2 = f1.result(timeout=5), f2.result(timeout=5)

            assert len(exclusive_starts) == 1
            statuses = sorted([r1.status, r2.status])
            assert statuses == ["blocked", "running"]
            running_res = r1 if r1.status == "running" else r2
            blocked_res = r2 if r1.status == "running" else r1
            blocked_payload = json.loads(blocked_res.model_output())
            assert blocked_payload["reason"] == "already_running"
            assert blocked_payload["restarted"] is False
            assert blocked_payload["existing_task_id"] == running_res.result["task_id"]
            assert len(runtime_tool_tasks_snapshot(agent)["active_tasks"]) == 1
        finally:
            release_exclusive.set()
        assert tools.execute_tool_result("wait_tool_task", {"task_id": running_res.result["task_id"], "wait_seconds": 5}).status == "completed"

        # Normal same-name tools without tool_exclusive_key execute concurrently (both reach barrier).
        with ThreadPoolExecutor(max_workers=2) as pool:
            p1 = pool.submit(tools.execute_tool_result, "parallel_query", {})
            p2 = pool.submit(tools.execute_tool_result, "parallel_query", {})
            assert p1.result(timeout=5).status == "completed"
            assert p2.result(timeout=5).status == "completed"


def test_unread_finished_task_is_preserved_across_window_limit_and_eviction_and_matches_unknown_error():
    """An unread exposed finished task stays visible in unread_finished_tasks even after 9+ delivered tasks & 260 short calls."""
    agent = SimpleNamespace(config={"toolExecutionTimeoutSec": 0.5})
    gate = threading.Event()

    def background_job():
        report_tool_progress({"state": "working"}, request_report=True)
        gate.wait(timeout=5)
        return json.dumps({"status": "blocked", "detail": "unread_result"})

    with tool_task_scope(agent):
        tools = BaseTool(agent)
        tools.function_map["bg_job"] = background_job
        tools.function_map["short_query"] = lambda: json.dumps({"status": "success"})

        unread_id = tools.execute_tool_result("bg_job", {}).result["task_id"]
        gate.set()
        assert agent._tool_task_registry.get(unread_id).done.wait(timeout=5)

        delivered_ids = []
        for _ in range(10):
            gate.clear()
            tid = tools.execute_tool_result("bg_job", {}).result["task_id"]
            gate.set()
            assert tools.execute_tool_result("wait_tool_task", {"task_id": tid, "wait_seconds": 5}).status == "blocked"
            delivered_ids.append(tid)

        # Even 260 synchronous short queries cannot evict the unread task or pollute finished_tasks.
        for _ in range(260):
            assert tools.execute_tool_result("short_query", {}).status == "completed"

        snap = runtime_tool_tasks_snapshot(agent)
        assert snap["active_tasks"] == []
        assert [item["task_id"] for item in snap["unread_finished_tasks"]] == [unread_id]
        assert snap["unread_finished_tasks"][0]["result_delivered"] is False
        assert [item["task_id"] for item in snap["finished_tasks"]] == delivered_ids[-8:]
        assert snap["finished_tasks_truncated"] is True
        assert snap["omitted_finished_task_count"] == 2

        # Unknown-task error receipt stays consistent with the snapshot.
        unknown = tools.execute_tool_result("read_tool_task", {"task_id": "nonexistent_id"})
        assert unknown.status == "exception"
        unknown_body = json.loads(unknown.model_output())
        assert unknown_body["unread_finished_tasks"] == snap["unread_finished_tasks"]
        assert unknown_body["finished_tasks"] == snap["finished_tasks"]
        assert unknown_body["finished_tasks_truncated"] is True
        assert unknown_body["omitted_finished_task_count"] == 2

        # The first unread task is still readable and then moves out of unread_finished_tasks.
        read_unread = tools.execute_tool_result("read_tool_task", {"task_id": unread_id})
        assert read_unread.status == "blocked"
        assert json.loads(read_unread.model_output())["detail"] == "unread_result"
        after_snap = runtime_tool_tasks_snapshot(agent)
        assert after_snap["unread_finished_tasks"] == []


def test_synchronous_blocked_exclusive_controller_is_distinguished_from_never_started():
    """An exclusive controller returning blocked before its first running report is tracked; ordinary short tools are not."""
    agent = SimpleNamespace(config={"toolExecutionTimeoutSec": 1.0})

    def immediate_blocked_controller():
        return json.dumps({"status": "blocked", "reason": "window_not_ready"})

    immediate_blocked_controller.tool_exclusive_key = "start_desktop_task"

    with tool_task_scope(agent):
        tools = BaseTool(agent)
        tools.function_map["start_desktop_task"] = immediate_blocked_controller
        tools.function_map["list_windows"] = lambda: json.dumps({"status": "success", "windows": []})

        # Before any controller call: only ordinary short tools ran -> still indistinguishable from never started.
        assert tools.execute_tool_result("list_windows", {}).status == "completed"
        before_snap = runtime_tool_tasks_snapshot(agent)
        assert before_snap["active_tasks"] == []
        assert before_snap["unread_finished_tasks"] == []
        assert before_snap["finished_tasks"] == []

        # Controller returns blocked synchronously (before any running snapshot).
        res = tools.execute_tool_result("start_desktop_task", {})
        assert res.status == "blocked"

        after_snap = runtime_tool_tasks_snapshot(agent)
        assert after_snap["active_tasks"] == []
        assert after_snap["unread_finished_tasks"] == []
        assert len(after_snap["finished_tasks"]) == 1
        entry = after_snap["finished_tasks"][0]
        assert entry["tool"] == "start_desktop_task"
        assert entry["exclusive_key"] == "start_desktop_task"
        assert entry["status"] == "blocked"
        assert entry["finished"] is True
        assert entry["handle_exposed"] is False
        assert entry["result_delivered"] is True


def test_eviction_prefers_delivered_tracked_tasks_over_unread_tracked_tasks():
    """Even when 260 delivered tracked tasks exceed registry capacity (256), an unread task is never evicted."""
    agent = SimpleNamespace(config={"toolExecutionTimeoutSec": 0.5})
    gate = threading.Event()

    def background_job():
        report_tool_progress({"state": "working"}, request_report=True)
        gate.wait(timeout=5)
        return json.dumps({"status": "completed", "tag": "kept_unread"})

    def sync_exclusive():
        return json.dumps({"status": "blocked"})

    sync_exclusive.tool_exclusive_key = "sync_exclusive"

    with tool_task_scope(agent):
        tools = BaseTool(agent)
        tools.function_map["bg_job"] = background_job
        tools.function_map["sync_exclusive"] = sync_exclusive

        unread_id = tools.execute_tool_result("bg_job", {}).result["task_id"]
        gate.set()
        assert agent._tool_task_registry.get(unread_id).done.wait(timeout=5)

        for _ in range(260):
            assert tools.execute_tool_result("sync_exclusive", {}).status == "blocked"

        snap = runtime_tool_tasks_snapshot(agent)
        assert [item["task_id"] for item in snap["unread_finished_tasks"]] == [unread_id]
        assert snap["finished_tasks_truncated"] is True
        assert json.loads(tools.execute_tool_result("read_tool_task", {"task_id": unread_id}).model_output())["tag"] == "kept_unread"


def test_closed_scope_rejects_prior_handles_without_cancelling_or_leaking_old_results():
    """After tool_task_scope exits (before any new run), read/wait/stop return structured unknown matching empty snapshot."""
    agent = SimpleNamespace(config={"toolExecutionTimeoutSec": 0.5})
    released = threading.Event()
    running_stopped = threading.Event()

    def finished_job():
        report_tool_progress({"state": "ready"}, request_report=True)
        released.wait(timeout=5)
        return json.dumps({"status": "blocked", "details": "OLD_RUN_RAW_RESULT"})

    def still_running_job(agent=None):
        report_tool_progress({"state": "busy"}, request_report=True)
        source = cancel_source_from_agent(agent)
        try:
            while True:
                raise_if_cancel_requested(source)
                time.sleep(0.01)
        finally:
            running_stopped.set()

    finished_job.tool_exclusive_key = "demo_job"
    still_running_job.tool_cooperative_cancellation = True
    tools = BaseTool(agent)
    tools.function_map["demo_job"] = finished_job
    tools.function_map["still_running_job"] = still_running_job

    with tool_task_scope(agent):
        try:
            tid = tools.execute_tool_result("demo_job", {}).result["task_id"]
            old_task = agent._tool_task_registry.get(tid)
        finally:
            released.set()
        assert old_task.done.wait(timeout=5)
        # Also leave a second running task to verify tool_task_scope cleanup still stops and joins it.
        active_tid = tools.execute_tool_result("still_running_job", {}).result["task_id"]
        assert active_tid != tid

    assert running_stopped.is_set()
    assert old_task.cancel.is_set() is False

    def assert_rejected_consistently():
        empty = runtime_tool_tasks_snapshot(agent)
        assert all(not v for v in empty.values())
        for op, extra in (("read_tool_task", {}), ("wait_tool_task", {"wait_seconds": 0}), ("stop_tool_task", {})):
            res = tools.execute_tool_result(op, {"task_id": tid, **extra})
            body = json.loads(res.model_output())
            assert res.status == "exception"
            assert body["known_task"] is False
            assert all(body[k] == v for k, v in empty.items())
            assert "OLD_RUN_RAW_RESULT" not in json.dumps(body, ensure_ascii=False)

    assert_rejected_consistently()
    assert old_task.cancel.is_set() is False

    with tool_task_scope(agent):
        assert_rejected_consistently()
