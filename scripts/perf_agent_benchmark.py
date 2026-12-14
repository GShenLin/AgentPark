"""Repeatable AgentPark agent-runtime performance benchmark suite.

Measures core Agent hot paths in isolated temporary directories (no network,
no live user memory/config mutation):
  1. Tool/skill discovery, skill loading, and history load + projection scaling.
  2. End-to-end streaming delta pipeline (AgentStreamRuntime -> Sink -> LiveStore).
  3. OpenAI Responses SSE normalizer & parallel tool-call dispatch/guard overhead.
  4. Multi-session store & memory append / deduplicated-append / read scaling.
  5. Multi-agent concurrent turn execution & shared-store contention.

Usage:
  python scripts/perf_agent_benchmark.py
  python scripts/perf_agent_benchmark.py --json
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
from pathlib import Path
import sys
import tempfile
import time
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from nodes.agent_history import load_agent_history_messages
from nodes.agent_stream_runtime import AgentStreamRuntime
from scripts.perf_agent_bench_cases import (
    bench_agent_preparation_and_discovery,
    bench_provider_stream_and_tool_dispatch,
    bench_streaming_event_pipeline,
    build_sink,
    init_temp_node,
    stats,
)
from src.conversation_context.settings import ConversationSettings
from src.node_storage.memory.reader import load_node_conversation
from src.node_storage.memory.writer import append_node_memory_entry, append_node_memory_entry_once
from src.node_storage.node_session_store import create_session, list_sessions, record_session_completion
from src.node_storage.state_store import _is_node_stop_requested
from src.web_backend.node_live_output import NodeLiveOutputStore


def bench_memory_and_session_scaling() -> dict[str, Any]:
    session_scaling: dict[str, Any] = {}
    memory_scaling: dict[str, Any] = {}
    with tempfile.TemporaryDirectory(prefix="ap-bench-store-") as tmp:
        root = Path(tmp)
        for sess_count in (5, 30, 100):
            cfg_path, _, _ = init_temp_node(root, f"sess_{sess_count}", entries=0)
            created_ids = [create_session(cfg_path, f"Session {i}")["id"] for i in range(sess_count)]
            list_times = []
            for _ in range(20):
                s0 = time.perf_counter()
                rows = list_sessions(cfg_path)
                assert len(rows) == sess_count + 1
                list_times.append((time.perf_counter() - s0) * 1000)
            comp_times = []
            target_id = created_ids[-1]
            for _ in range(20):
                s0 = time.perf_counter()
                record_session_completion(cfg_path, target_id)
                comp_times.append((time.perf_counter() - s0) * 1000)
            session_scaling[str(sess_count)] = {
                "list_sessions": stats(list_times),
                "record_session_completion": stats(comp_times),
            }

        for hist_count in (50, 200, 500):
            _, mem_path, msg_path = init_temp_node(root, f"mem_{hist_count}", entries=hist_count)
            append_times = []
            for i in range(20):
                s0 = time.perf_counter()
                append_node_memory_entry(mem_path, msg_path, "assistant", {"role": "assistant", "text": f"app_{i}"})
                append_times.append((time.perf_counter() - s0) * 1000)
            once_times = []
            for i in range(20):
                s0 = time.perf_counter()
                append_node_memory_entry_once(
                    mem_path, msg_path, "assistant",
                    {"id": f"dedup_{hist_count}_{i}", "role": "assistant", "text": f"once_{i}"},
                )
                once_times.append((time.perf_counter() - s0) * 1000)
            read_times = []
            for _ in range(10):
                s0 = time.perf_counter()
                conv = load_node_conversation(mem_path, msg_path, running=False)
                assert len(conv) > 0
                read_times.append((time.perf_counter() - s0) * 1000)
            memory_scaling[str(hist_count)] = {
                "append_entry": stats(append_times),
                "append_entry_once": stats(once_times),
                "load_conversation": stats(read_times),
            }

    return {"session_store": session_scaling, "memory_store": memory_scaling}


def bench_multi_agent_concurrent_turns() -> dict[str, Any]:
    live_store = NodeLiveOutputStore()
    settings = ConversationSettings()
    results: dict[str, Any] = {}
    with tempfile.TemporaryDirectory(prefix="ap-bench-conc-") as tmp:
        root = Path(tmp)
        for agents in (1, 4, 8):
            nodes = [
                init_temp_node(root / f"pool_{agents}", f"agent_{a}", entries=40)
                for a in range(agents)
            ]
            session_ids = [create_session(cfg, "Work Session")["id"] for cfg, _, _ in nodes]

            def run_agent_turns(idx: int) -> list[float]:
                cfg, mem_p, msg_p = nodes[idx]
                sid = session_ids[idx]
                node_name = f"pool_{agents}_agent_{idx}"
                latencies = []
                for turn in range(5):
                    t0 = time.perf_counter()
                    _ = load_agent_history_messages(
                        memory_path=mem_p, messages_path=msg_p, current_message=None,
                        provider_id="openai", public_base_url="", settings=settings,
                    )
                    sink = build_sink(cfg, live_store, node_id=node_name, trace_id=f"tr_{idx}_{turn}")
                    runtime = AgentStreamRuntime(lambda ev, s=sink, c=cfg: (_is_node_stop_requested(c), s.handle(ev)))
                    for i in range(2):
                        runtime.on_tool_event({"type": "tool_call_start", "name": "read_file", "call_id": f"tc_{i}"})
                        runtime.on_tool_event({"type": "tool_call_end", "name": "read_file", "call_id": f"tc_{i}", "status": "completed"})
                    for _ in range(300):
                        runtime.on_stream_delta("token_chunk ", None)
                    runtime.emit_done(runtime.streamed_text)
                    append_node_memory_entry(mem_p, msg_p, "user", {"role": "user", "text": f"turn {turn}"})
                    append_node_memory_entry(mem_p, msg_p, "assistant", {"role": "assistant", "text": runtime.streamed_text})
                    record_session_completion(cfg, sid)
                    latencies.append((time.perf_counter() - t0) * 1000)
                return latencies

            w0 = time.perf_counter()
            all_turn_ms: list[float] = []
            with ThreadPoolExecutor(max_workers=agents) as pool:
                for fut in as_completed([pool.submit(run_agent_turns, i) for i in range(agents)]):
                    all_turn_ms.extend(fut.result())
            wall_ms = round((time.perf_counter() - w0) * 1000, 3)
            turn_stats = stats(all_turn_ms)
            turn_stats["wall_ms"] = wall_ms
            turn_stats["total_turns"] = agents * 5
            turn_stats["turns_per_sec"] = round((agents * 5) / max(0.0001, wall_ms / 1000.0), 2)
            results[f"{agents}_agents"] = turn_stats

    p95_1 = results["1_agents"]["p95_ms"]
    p95_8 = results["8_agents"]["p95_ms"]
    return {
        "concurrency_levels": results,
        "p95_slowdown_8_vs_1": round(p95_8 / max(0.01, p95_1), 2),
    }


def run_all() -> dict[str, Any]:
    return {
        "agent_preparation_and_discovery": bench_agent_preparation_and_discovery(),
        "streaming_event_pipeline": bench_streaming_event_pipeline(),
        "provider_stream_and_tool_dispatch": bench_provider_stream_and_tool_dispatch(),
        "memory_and_session_scaling": bench_memory_and_session_scaling(),
        "multi_agent_concurrent_turns": bench_multi_agent_concurrent_turns(),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Run AgentPark agent-runtime performance benchmarks.")
    parser.add_argument("--json", action="store_true", help="Output raw JSON report.")
    _ = parser.parse_args()
    print(json.dumps(run_all(), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
