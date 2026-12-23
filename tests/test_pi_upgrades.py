"""Tests for Pi-inspired upgrades: streaming read_file, bounded PipeReader spill,
per-file mutation lock + fuzzy patch matching, and crash-safe O(1) tree JSONL sessions.
"""
from __future__ import annotations

import json
import os
import sys
import threading
import time
from pathlib import Path

import pytest

from functions.apply_patch_tool import apply_patch
from functions.console_output_accumulator import BoundedStreamAccumulator
from functions.console_progress_watchdog import PytestProgressWatchdog
from functions.console_tools import execute_console_command
from functions.file_read_tools import read_file
from functions.file_write_tools import write_file
from src.node_storage.node_memory_store import (
    append_node_memory_entry,
    clear_conversation_history,
    load_node_conversation,
    load_recent_node_memory_records,
)
from src.node_storage.session_tree import (
    extract_branch_records,
    has_session_tree,
    load_session_tree,
    record_compaction,
    record_context_edit,
    session_tree_path,
    set_node_label,
    switch_branch,
)


def test_streaming_read_file_handles_huge_single_line_and_fast_skip(tmp_path):
    minified = tmp_path / "bundle.min.js"
    minified.write_text('{"data":"' + ("x" * (5 * 1024 * 1024)) + '"}', encoding="utf-8")

    t0 = time.perf_counter()
    res = json.loads(read_file(str(minified)))
    elapsed_ms = (time.perf_counter() - t0) * 1000

    assert res["status"] == "success"
    assert res["output_truncated"] is True
    assert res["single_line_exceeded_limit"] is True
    assert "rg_search_text" in res["next_action"]
    assert elapsed_ms < 100  # Sub-millisecond streaming; never loads 5MB line

    # Fast-skip to deep line range
    big = tmp_path / "lines.txt"
    big.write_text("".join(f"line-{i}\n" for i in range(1, 5001)), encoding="utf-8")
    r2 = json.loads(read_file(str(big), start_line=4995, end_line=4998))
    assert r2["status"] == "success"
    assert r2["read_lines"] == "4995-4998"
    assert "line-4995" in r2["content"] and "line-4998" in r2["content"]
    assert "line-4999" not in r2["content"]


def test_bounded_stream_accumulator_spills_safely_with_utf8_and_watchdog(tmp_path):
    acc = BoundedStreamAccumulator(max_bytes=4096, stream_name="stdout", spill_dir=str(tmp_path))
    wd = PytestProgressWatchdog(stdout_chunks=acc, timeout_seconds=10.0, started_at=0.0)

    cjk_line = "测试中文输出行::test_ok PASSED\n".encode("utf-8")
    for i in range(300):
        acc.append(f"tests/test_a.py::test_{i} PASSED ".encode("utf-8") + cjk_line)
        if i % 50 == 0:
            wd.observe(now=1.0 + i * 0.01)
    wd.observe(now=5.0)
    assert wd.snapshot(now=5.0).progress_events >= 100

    snap = acc.finalize()
    assert snap.spilled is True
    assert snap.spill_path is not None and os.path.isfile(snap.spill_path)
    assert snap.total_bytes > 4096
    assert len(snap.tail_bytes) <= 4096
    # UTF-8 boundary clamping produces clean decodable UTF-8
    snap.head_bytes.decode("utf-8")
    snap.tail_bytes.decode("utf-8")
    assert Path(snap.spill_path).stat().st_size == snap.total_bytes


def test_execute_console_command_spills_large_stdout_to_file():
    prefix = "& " if os.name == "nt" else ""
    cmd = f'{prefix}"{sys.executable}" -c "print(\'A\' * 320000)"'
    res = json.loads(execute_console_command(cmd, timeout_seconds=15))
    assert res["status"] == "success", res
    assert res["stdout_spilled"] is True
    spill_path = res["stdout_full_output_path"]
    assert os.path.isfile(spill_path)
    try:
        assert os.path.getsize(spill_path) >= 320000
    finally:
        os.remove(spill_path)


def test_apply_patch_fuzzy_unique_match_crlf_bom_preservation_and_ambiguity_rejection(tmp_path):
    target = tmp_path / "sample.py"
    original = "\ufeff# Title \u2014 demo  \r\nmsg = \u201chello\u201d  \r\nvalue = 1\r\n"
    target.write_bytes(original.encode("utf-8"))

    # Patch uses ASCII dash/quotes and trimmed trailing spaces -> unique fuzzy match succeeds!
    patch = (
        "*** Begin Patch\n"
        f"*** Update File: {target}\n"
        "@@\n"
        " # Title - demo\n"
        '-msg = "hello"\n'
        '+msg = "world"\n'
        " value = 1\n"
        "*** End Patch"
    )
    res = json.loads(apply_patch(patch))
    assert res["status"] == "success"
    raw = target.read_bytes().decode("utf-8")
    assert raw.startswith("\ufeff")
    assert "\r\n" in raw and "\n" not in raw.replace("\r\n", "")
    assert 'msg = "world"\r\n' in raw

    # Ambiguous fuzzy match MUST be rejected cleanly (never guesses).
    dup = tmp_path / "dup.txt"
    dup.write_text("item \u2014 x  \nitem \u2014 x\n", encoding="utf-8")
    bad_patch = (
        "*** Begin Patch\n"
        f"*** Update File: {dup}\n"
        "@@\n"
        "-item - x\n"
        "+item - y\n"
        "*** End Patch"
    )
    bad = json.loads(apply_patch(bad_patch))
    assert bad["status"] == "error"
    assert "Ambiguous" in bad["error"]


def test_per_file_mutation_lock_serializes_concurrent_writes(tmp_path):
    target = tmp_path / "counter.txt"
    target.write_text("\n".join(f"line_{i}=0" for i in range(10)) + "\n", encoding="utf-8")
    errors = []

    def worker(idx: int) -> None:
        patch = (
            "*** Begin Patch\n"
            f"*** Update File: {target}\n"
            "@@\n"
            f"-line_{idx}=0\n"
            f"+line_{idx}=1\n"
            "*** End Patch"
        )
        res = json.loads(apply_patch(patch))
        if res.get("status") != "success":
            errors.append(res)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(10)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)

    assert errors == []
    content = target.read_text(encoding="utf-8")
    for i in range(10):
        assert f"line_{i}=1" in content

    # write_file shares the same canonical lock and still works cleanly
    w = json.loads(write_file(str(target), "final\n"))
    assert w["status"] == "success"


def test_tree_jsonl_session_branching_context_edit_labels_compaction_and_recovery(tmp_path):
    mem = str(tmp_path / "memory.md")
    msg = str(tmp_path / "messages.jsonl")

    # Start as normal linear session (no tree file overhead yet!)
    append_node_memory_entry(mem, msg, "user", {"id": "u1", "text": "Root question"})
    append_node_memory_entry(mem, msg, "assistant", {"id": "a1", "text": "Root answer"})
    append_node_memory_entry(mem, msg, "user", {"id": "u2a", "text": "Branch A question"})
    append_node_memory_entry(mem, msg, "assistant", {"id": "a2a", "text": "Branch A answer"})
    assert not has_session_tree(str(tmp_path))

    # Branch in-place back to a1 with a summary of abandoned Branch A!
    snap = switch_branch(mem, msg, "a1", summary="Explored A, switching to B", read_files=["foo.py"])
    assert has_session_tree(str(tmp_path))
    assert snap.active_leaf_id is not None and snap.active_leaf_id.startswith("bs_")

    # New turns append automatically onto Branch B!
    append_node_memory_entry(mem, msg, "user", {"id": "u2b", "text": "Branch B question"})
    append_node_memory_entry(mem, msg, "assistant", {"id": "a2b", "text": "Branch B answer"})

    # Conversation UI and LLM context replay see ONLY Branch B (u1, a1, u2b, a2b)
    conv_b = load_node_conversation(mem, msg, running=False)
    assert [m["id"] for m in conv_b] == ["u1", "a1", "u2b", "a2b"]
    recent_b = load_recent_node_memory_records(mem, msg, limit=10)
    assert [m["id"] for m in recent_b] == ["u1", "a1", "u2b", "a2b"]

    # Branch-local context_edit on Branch B hides a1 ONLY on Branch B!
    record_context_edit(mem, msg, "a1", None)
    assert [m["id"] for m in load_node_conversation(mem, msg, running=False)] == ["u1", "u2b", "a2b"]

    # Switch back to Branch A -> a1 is NOT hidden on Branch A, and Branch A turns are intact!
    switch_branch(mem, msg, "a2a")
    assert [m["id"] for m in load_node_conversation(mem, msg, running=False)] == ["u1", "a1", "u2a", "a2a"]

    # Labels, compaction metadata, and O(1) children lookup
    set_node_label(mem, msg, "a1", "checkpoint-1")
    comp_snap = record_compaction(
        mem, msg, summary="Summary so far", first_kept_id="u2a", tokens_before=12000, modified_files=["bar.py"],
    )
    assert comp_snap.labels["a1"] == "checkpoint-1"
    assert comp_snap.active_compaction is not None and comp_snap.active_compaction["modified_files"] == ["bar.py"]
    assert len(comp_snap.get_children("a1")) == 2  # u2a and bs_...

    # Fork extracts exact root->leaf records cleanly
    forked_b = extract_branch_records(mem, msg, leaf_id="a2b")
    assert [m["id"] for m in forked_b] == ["u1", "a1", "u2b", "a2b"]

    # Corrupt trailing line in session_tree.jsonl is tolerated gracefully
    with open(session_tree_path(str(tmp_path)), "a", encoding="utf-8") as f:
        f.write('{"type":"branch_head","truncated":\n')
    recovered = load_session_tree(mem, msg)
    assert recovered.labels["a1"] == "checkpoint-1"

    # Clear removes tree overlay cleanly
    clear_conversation_history(mem, msg)
    assert not has_session_tree(str(tmp_path))


from tests.test_node_message_queue import queue_app  # noqa: F401
from tests.test_node_session_management import GRAPH, URL


def test_session_tree_http_api_branch_edit_label_and_fork(queue_app):  # noqa: F811
    from src.node_storage.node_execution_context import resolve_node_storage_paths

    client, _, config_path = queue_app
    paths = resolve_node_storage_paths(config_path, session_id="default")
    mem, msg = paths["memory_path"], paths["messages_path"]
    append_node_memory_entry(mem, msg, "user", {"id": "m1", "text": "Hello"})
    append_node_memory_entry(mem, msg, "assistant", {"id": "m2", "text": "Hi"})
    append_node_memory_entry(mem, msg, "user", {"id": "m3", "text": "Branch 1"})

    tree_resp = client.get(f"{URL}/default/tree", params=GRAPH)
    assert tree_resp.status_code == 200
    assert tree_resp.json()["tree"]["active_path_ids"] == ["m1", "m2", "m3"]

    lbl = client.post(f"{URL}/default/label", params=GRAPH, json={"target_id": "m2", "label": "good-base"})
    assert lbl.status_code == 200 and lbl.json()["tree"]["labels"]["m2"] == "good-base"

    br = client.post(f"{URL}/default/branch", params=GRAPH, json={"target_id": "m2"})
    assert br.status_code == 200 and br.json()["tree"]["active_leaf_id"] == "m2"

    ed = client.post(f"{URL}/default/context-edit", params=GRAPH, json={"target_id": "m1", "replacement": "Edited Hello"})
    assert ed.status_code == 200

    fk = client.post(f"{URL}/default/branch", params=GRAPH, json={"target_id": "m2", "fork": True, "title": "Forked Branch"})
    assert fk.status_code == 200
    body = fk.json()
    assert body["forked"] is True and body["record_count"] == 2
    assert body["session"]["title"] == "Forked Branch"
