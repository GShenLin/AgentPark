"""Benchmark cases 1-3 for AgentPark agent-runtime performance."""
from __future__ import annotations

import json
from pathlib import Path
import statistics
import tempfile
import time
from typing import Any

from nodes.agent_history import load_agent_history_messages
from nodes.agent_skill_loader import list_available_skill_options, load_node_skills
from nodes.agent_stream_runtime import AgentStreamRuntime
from nodes.agent_tool_loader import list_available_tool_options
from src.base_agent import BaseAgent
from src.capabilities.discovery_cache import invalidate_discovery_cache
from src.conversation_context.settings import ConversationSettings
from src.node_storage.memory.writer import append_node_memory_entry, ensure_node_memory_files
from src.node_storage.state_store import _is_node_stop_requested
from src.providers.openai_responses_stream_normalizer import OpenAIResponsesStreamEventNormalizer
from src.providers.tool_call_execution import execute_tool_call_envelopes_parallel
from src.providers.tool_loop_guard import ToolLoopGuard
from src.tool.tool_call_protocol import ToolCallEnvelope, ToolCallExecution
from src.web_backend.node_live_output import NodeLiveOutputStore
from src.web_backend.node_runtime_events.sink import NodeRuntimeEventSink


def pct(samples_ms: list[float], p: float) -> float:
    if not samples_ms:
        return 0.0
    ordered = sorted(samples_ms)
    idx = min(len(ordered) - 1, max(0, int(round((len(ordered) - 1) * p))))
    return round(ordered[idx], 3)


def stats(samples_ms: list[float]) -> dict[str, float]:
    return {
        "n": len(samples_ms),
        "mean_ms": round(statistics.fmean(samples_ms), 3),
        "p50_ms": pct(samples_ms, 0.50),
        "p95_ms": pct(samples_ms, 0.95),
        "max_ms": round(max(samples_ms), 3),
    }


def init_temp_node(root: Path, name: str, entries: int = 0) -> tuple[str, str, str]:
    node_dir = root / name
    node_dir.mkdir(parents=True, exist_ok=True)
    config_path = str(node_dir / "config.json")
    memory_path = str(node_dir / "memory.md")
    messages_path = str(node_dir / "messages.jsonl")
    Path(config_path).write_text(
        json.dumps({"node_id": name, "type_id": "agent_node", "state": "idle"}, ensure_ascii=False),
        encoding="utf-8",
    )
    ensure_node_memory_files(memory_path, messages_path)
    for idx in range(entries):
        role = "user" if idx % 2 == 0 else "assistant"
        text = f"[{idx:04d}] Agent benchmark conversation turn payload " + ("x" * 240)
        append_node_memory_entry(memory_path, messages_path, role, {"role": role, "text": text})
    return config_path, memory_path, messages_path


def _noop(*_args: Any, **_kwargs: Any) -> None:
    return None


def build_sink(
    config_path: str,
    live_store: NodeLiveOutputStore,
    *,
    graph_id: str = "bench_graph",
    node_id: str = "agent_1",
    trace_id: str = "trace_1",
) -> NodeRuntimeEventSink:
    return NodeRuntimeEventSink(
        graph_id=graph_id,
        node_id=node_id,
        node_type_id="agent_node",
        config_path=config_path,
        trace_id=trace_id,
        depth=0,
        stream_last_text="",
        log_graph_event=_noop,
        append_tool_call_entry=_noop,
        update_live_output=live_store.update,
        update_live_thinking=live_store.update_thinking,
        update_live_activity=live_store.update_activity,
        remove_live_activity=live_store.remove_activity,
        publish_live_event=live_store.publish_event,
        publish_completion_event=live_store.publish_completion_event,
        append_runtime_log=_noop,
        emit_runtime_event=_noop,
        conversation_directory=str(Path(config_path).parent),
    )


def bench_agent_preparation_and_discovery() -> dict[str, Any]:
    invalidate_discovery_cache()
    t0 = time.perf_counter()
    tools = list_available_tool_options()
    tool_cold_ms = round((time.perf_counter() - t0) * 1000, 3)

    t0 = time.perf_counter()
    for _ in range(50):
        list_available_tool_options()
    tool_warm_ms = round(((time.perf_counter() - t0) * 1000) / 50, 3)

    invalidate_discovery_cache("skills")
    t0 = time.perf_counter()
    skills = list_available_skill_options()
    skill_cold_ms = round((time.perf_counter() - t0) * 1000, 3)

    t0 = time.perf_counter()
    for _ in range(50):
        list_available_skill_options()
    skill_warm_ms = round(((time.perf_counter() - t0) * 1000) / 50, 3)

    sample_skills = [item["value"] for item in skills[:8]]
    skill_load = {"count": len(sample_skills), "cold_ms": 0.0, "warm_mean_ms": 0.0}
    if sample_skills:
        t0 = time.perf_counter()
        load_node_skills(sample_skills)
        skill_load["cold_ms"] = round((time.perf_counter() - t0) * 1000, 3)
        times = []
        for _ in range(10):
            s0 = time.perf_counter()
            load_node_skills(sample_skills)
            times.append((time.perf_counter() - s0) * 1000)
        skill_load["warm_mean_ms"] = round(statistics.fmean(times), 3)

    settings = ConversationSettings()
    history_scaling: dict[str, Any] = {}
    with tempfile.TemporaryDirectory(prefix="ap-bench-hist-") as tmp:
        root = Path(tmp)
        for count in (50, 200, 500):
            _, mem_path, msg_path = init_temp_node(root, f"hist_{count}", entries=count)
            samples = []
            projected_len = 0
            for _ in range(5):
                s0 = time.perf_counter()
                msgs = load_agent_history_messages(
                    memory_path=mem_path,
                    messages_path=msg_path,
                    current_message=None,
                    provider_id="openai",
                    public_base_url="",
                    settings=settings,
                    prepare_checkpoint=False,
                )
                samples.append((time.perf_counter() - s0) * 1000)
                projected_len = len(msgs)
            hist_stats = stats(samples)
            hist_stats["projected_messages"] = projected_len
            hist_stats["ms_per_100_msgs"] = round(hist_stats["mean_ms"] / max(1, count) * 100, 3)
            history_scaling[str(count)] = hist_stats

    return {
        "tool_discovery": {"count": len(tools), "cold_ms": tool_cold_ms, "warm_mean_ms": tool_warm_ms},
        "skill_discovery": {"count": len(skills), "cold_ms": skill_cold_ms, "warm_mean_ms": skill_warm_ms},
        "skill_load": skill_load,
        "history_load_and_projection": history_scaling,
    }


def bench_streaming_event_pipeline() -> dict[str, Any]:
    live_store = NodeLiveOutputStore()
    results: dict[str, Any] = {}
    chunk = "AgentChunk12"
    with tempfile.TemporaryDirectory(prefix="ap-bench-stream-") as tmp:
        root = Path(tmp)
        for delta_count in (500, 2000, 5000):
            config_path, _, _ = init_temp_node(root, f"stream_{delta_count}", entries=0)
            sink = build_sink(config_path, live_store, node_id=f"node_{delta_count}")

            def emit_event(payload: dict[str, Any]) -> None:
                _is_node_stop_requested(config_path)
                sink.handle(payload)
                _is_node_stop_requested(config_path)

            runtime = AgentStreamRuntime(emit_event)
            t0 = time.perf_counter()
            for _ in range(100):
                runtime.on_thinking_delta(chunk, None)
            for i in range(5):
                cid = f"call_{i}"
                runtime.on_tool_event({"type": "tool_call_start", "name": "read_file", "call_id": cid, "arguments": {"path": "a.py"}})
                runtime.on_tool_event({"type": "tool_call_end", "name": "read_file", "call_id": cid, "status": "completed", "duration_ms": 2.0})
            for _ in range(delta_count):
                runtime.on_stream_delta(chunk, None)
            runtime.emit_done(runtime.streamed_text)
            elapsed_ms = (time.perf_counter() - t0) * 1000
            results[str(delta_count)] = {
                "total_ms": round(elapsed_ms, 3),
                "total_events": 100 + 10 + delta_count + 1,
                "us_per_delta": round((elapsed_ms * 1000) / max(1, delta_count), 2),
                "output_chars": len(runtime.streamed_text),
            }

        cfg_stop, _, _ = init_temp_node(root, "stop_check", entries=0)
        t0 = time.perf_counter()
        for _ in range(2000):
            _is_node_stop_requested(cfg_stop)
        stop_ms = round((time.perf_counter() - t0) * 1000, 3)

    d500 = results["500"]["total_ms"]
    d2000 = results["2000"]["total_ms"]
    d5000 = results["5000"]["total_ms"]
    return {
        "pipeline_scales": results,
        "scaling_500_to_2000_time_ratio": round(d2000 / max(0.001, d500), 2),
        "scaling_500_to_5000_time_ratio": round(d5000 / max(0.001, d500), 2),
        "stop_check_2000_calls_ms": stop_ms,
        "stop_check_us_per_call": round((stop_ms * 1000) / 2000, 2),
    }


def bench_provider_stream_and_tool_dispatch() -> dict[str, Any]:
    sse_payloads = [json.dumps({"type": "response.created", "response": {"id": "resp_1", "status": "in_progress"}})]
    sse_payloads.append(json.dumps({
        "type": "response.output_item.added", "output_index": 0,
        "item": {"id": "rs_1", "type": "reasoning", "status": "in_progress"},
    }))
    for _ in range(200):
        sse_payloads.append(json.dumps({"type": "response.reasoning_summary_text.delta", "item_id": "rs_1", "delta": "think "}))
    sse_payloads.append(json.dumps({
        "type": "response.output_item.added", "output_index": 1,
        "item": {"id": "msg_1", "type": "message", "role": "assistant", "content": []},
    }))
    for i in range(1500):
        sse_payloads.append(json.dumps({"type": "response.output_text.delta", "item_id": "msg_1", "delta": f"tok{i % 10} "}))
    for t in range(4):
        cid = f"fc_{t}"
        sse_payloads.append(json.dumps({
            "type": "response.output_item.added", "output_index": 2 + t,
            "item": {"id": cid, "call_id": cid, "type": "function_call", "name": "rg_search_text", "arguments": ""},
        }))
        for _ in range(73):
            sse_payloads.append(json.dumps({"type": "response.function_call_arguments.delta", "item_id": cid, "delta": "a"}))
        sse_payloads.append(json.dumps({
            "type": "response.function_call_arguments.done", "item_id": cid,
            "arguments": json.dumps({"query": f"q{t}", "root": "."}),
        }))
    sse_payloads.append(json.dumps({"type": "response.completed", "response": {"id": "resp_1", "status": "completed"}}))

    t0 = time.perf_counter()
    normalizer = OpenAIResponsesStreamEventNormalizer()
    emitted = sum(len(normalizer.ingest_sse_data(payload)) for payload in sse_payloads)
    sse_ms = round((time.perf_counter() - t0) * 1000, 3)

    class _DummyAgent(BaseAgent):
        def Send(self, *args, **kwargs):
            return {}

        def _get_provider_config(self):
            return {"maxParallelToolCalls": 16}

    with tempfile.TemporaryDirectory(prefix="ap-bench-agent-") as tmp:
        dummy = _DummyAgent("openai", memory_file_path=str(Path(tmp) / "m.md"), internal_memory_enabled=False)

        def make_calls(n: int) -> list[ToolCallEnvelope]:
            return [
                ToolCallEnvelope(
                    name="rg_search_text",
                    call_id=f"c_{i}",
                    arguments={"query": f"sym_{i}", "root": "src"},
                    arguments_json=json.dumps({"query": f"sym_{i}", "root": "src"}),
                    provider="openai_responses",
                )
                for i in range(n)
            ]

        def noop_exec(call: ToolCallEnvelope) -> ToolCallExecution:
            return ToolCallExecution(func_name=call.name, call_id=call.call_id, cleaned_result="ok")

        def io_exec(call: ToolCallEnvelope) -> ToolCallExecution:
            time.sleep(0.01)
            return ToolCallExecution(func_name=call.name, call_id=call.call_id, cleaned_result="ok")

        dispatch_noop: dict[str, Any] = {}
        dispatch_io: dict[str, Any] = {}
        for batch in (1, 4, 8, 16):
            calls = make_calls(batch)
            noop_times = []
            for _ in range(20):
                guard = ToolLoopGuard()
                s0 = time.perf_counter()
                admitted = [c for c in calls if not guard.inspect_and_record(c).blocked]
                res = execute_tool_call_envelopes_parallel(
                    tool_calls=admitted,
                    execute_tool_call=noop_exec,
                    execute_tasks_parallel_ordered=dummy._execute_tasks_parallel_ordered,
                )
                assert len(res) == batch
                noop_times.append((time.perf_counter() - s0) * 1000)
            dispatch_noop[str(batch)] = stats(noop_times)

            io_times = []
            for _ in range(5):
                s0 = time.perf_counter()
                res = execute_tool_call_envelopes_parallel(
                    tool_calls=calls,
                    execute_tool_call=io_exec,
                    execute_tasks_parallel_ordered=dummy._execute_tasks_parallel_ordered,
                )
                assert len(res) == batch
                io_times.append((time.perf_counter() - s0) * 1000)
            io_stats = stats(io_times)
            io_stats["speedup_vs_serial_10ms"] = round((batch * 10.0) / max(0.01, io_stats["mean_ms"]), 2)
            dispatch_io[str(batch)] = io_stats

    return {
        "sse_normalizer": {
            "input_events": len(sse_payloads),
            "emitted_events": emitted,
            "total_ms": sse_ms,
            "us_per_event": round((sse_ms * 1000) / len(sse_payloads), 2),
            "events_per_sec": round(len(sse_payloads) / max(0.0001, sse_ms / 1000.0), 1),
        },
        "parallel_tool_dispatch_noop": dispatch_noop,
        "parallel_tool_dispatch_10ms_io": dispatch_io,
    }
