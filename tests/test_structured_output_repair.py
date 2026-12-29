from __future__ import annotations

import json
import pickle
import time
from datetime import datetime, timezone

import pytest

from src.analysis_report import (
    AnalysisReportContractError,
    finalize_analysis_report,
    finalize_analysis_report_json,
    parse_analysis_report_json,
)
from src.long_term_memory.contracts import Extraction, encode
from src.long_term_memory.pipeline import MemoryPipeline
from src.long_term_memory.settings import MemorySettings
from src.long_term_memory.store import MemoryStore
from src.node_storage.node_memory_records import write_jsonl_records
from src.structured_output_repair import (
    StructuredOutputParseError,
    default_json_repair,
    parse_or_repair_once,
)
from src.task_direction.task_direction_store import TaskDirectionStore


def test_parse_or_repair_once_skips_repair_on_valid_input():
    called = 0

    def spy_repair(raw, err):
        nonlocal called
        called += 1
        return default_json_repair(raw, err)

    raw = '{"rollout_summary": "ok", "rollout_slug": "slug"}'
    result = parse_or_repair_once(raw, Extraction.parse, repair_fn=spy_repair)
    assert result.repaired is False
    assert result.value == Extraction("ok", "slug")
    assert called == 0


def test_parse_or_repair_once_strips_code_fence_and_minor_prose_without_extra_turns():
    fenced = 'Sure, here is the JSON:\n```json\n{"rollout_summary": "fact", "rollout_slug": "slug-1"}\n```\n'
    res_fenced = parse_or_repair_once(fenced, Extraction.parse)
    assert res_fenced.repaired is True
    assert res_fenced.value == Extraction("fact", "slug-1")
    assert res_fenced.original_raw == fenced

    prose = 'Result follows:\n{"rollout_summary": "fact2", "rollout_slug": "slug-2"}\nThanks!'
    res_prose = parse_or_repair_once(prose, Extraction.parse)
    assert res_prose.repaired is True
    assert res_prose.value == Extraction("fact2", "slug-2")


@pytest.mark.parametrize("ambiguous_or_broken", [
    'First {"a": 1} and second {"b": 2}',
    '```json\n{"a": 1}\n```\n```json\n{"b": 2}\n```',
    '{"a": 1, "nested": {"b": 2}',  # truncated outer object must NEVER extract nested object!
    '{"a": 1,}',  # trailing comma must NOT be guessed/mutated
    'plain text without json',
])
def test_default_json_repair_returns_none_for_ambiguous_or_truncated_payloads(ambiguous_or_broken):
    assert default_json_repair(ambiguous_or_broken, ValueError("bad")) is None


def test_parse_or_repair_once_attempts_at_most_once_and_preserves_both_errors_picklably():
    attempts = 0

    def single_repair(raw, err):
        nonlocal attempts
        attempts += 1
        return default_json_repair(raw, err)

    # Fenced JSON that still violates Extraction's strict required-keys contract
    raw = '```json\n{"unexpected": 1}\n```'
    with pytest.raises(StructuredOutputParseError) as exc_info:
        parse_or_repair_once(raw, Extraction.parse, repair_fn=single_repair)

    err = exc_info.value
    assert attempts == 1
    assert err.repair_attempted is True
    assert err.original_raw == raw
    assert isinstance(err.original_error, json.JSONDecodeError)
    assert err.repair_error is not None
    assert "expected exactly these fields" in str(err.repair_error)
    assert "single local repair failed" in str(err)

    restored = pickle.loads(pickle.dumps(err))
    assert restored.original_raw == raw
    assert restored.repair_attempted is True
    assert str(restored) == str(err)


def test_long_term_memory_pipeline_repairs_fenced_responses_in_zero_extra_turns(tmp_path):
    node_dir = tmp_path / "node"
    node_dir.mkdir(parents=True)
    ts = datetime.fromtimestamp(time.time() - 7200, timezone.utc).isoformat()
    write_jsonl_records(
        str(node_dir / "messages.jsonl"),
        [
            {"id": "u1", "role": "user", "trace_id": "t1", "created_at": ts, "parts": [{"type": "text", "text": "Remember token alpha-99"}]},
            {"id": "a1", "role": "assistant", "trace_id": "t1", "created_at": ts, "parts": [{"type": "text", "text": "Saved alpha-99"}]},
        ],
    )
    store = MemoryStore(node_dir, "graph", "node")

    class _FencedModel:
        def __init__(self) -> None:
            self.calls = 0

        def complete(self, phase, _instructions, payload):
            self.calls += 1
            if phase == "extract":
                return "```json\n" + encode({"rollout_summary": "User uses token alpha-99.", "rollout_slug": "alpha-99"}) + "\n```"
            src_ids = [s["id"] for s in payload["sources"]]
            summary = (
                "v1\n\n## User Profile\n\n## User preferences\nalpha-99\n## General Tips\n\n## What's in Memory\n"
                + "\n".join(f"- memory:{sid} — t1" for sid in src_ids)
            )
            return "Here is the consolidated JSON:\n" + encode({"memory_summary": summary, "source_ids": src_ids})

    model = _FencedModel()
    report = MemoryPipeline(store, model, MemorySettings()).run()
    assert report["extracted"] == 1
    assert report["published"] is True
    assert model.calls == 2  # Exactly 1 extract + 1 consolidate, zero retry turns!


def test_analysis_report_repairs_fenced_json_payload_and_arguments(monkeypatch, tmp_path):
    class _Agent:
        def __init__(self, memory_path):
            self.current_memory_path = str(memory_path)
            self._agentpark_task_id = "task-repair-1"
            self.config = {}

    agent = _Agent(tmp_path / "memory.md")
    TaskDirectionStore.for_agent(agent).replace(
        expected_revision=0,
        state={
            "objective": "Verify report repair.",
            "hypotheses": [],
            "evidence": [],
            "unresolved_risks": [],
            "done_criteria": [{"id": "d.1", "statement": "Finish.", "status": "pending", "evidence_ids": []}],
        },
    )
    monkeypatch.setattr(
        "src.analysis_report.load_analysis_verification",
        lambda _agent: {"run_id": "run-ok-1", "gates": [{"name": "full_test", "status": "passed", "checks": [{"id": "c1", "status": "passed"}]}]},
    )

    payload = {
        "title": "Layered Audit",
        "conclusion": "All checks succeeded.",
        "decisive_evidence": [{"title": "Tests", "finding": "Green.", "source": "pytest"}],
        "priorities": [{"severity": "P2", "action": "Monitor.", "rationale": "Low risk."}],
        "appendix_sections": [{"title": "Details", "content": "Complete details."}],
        "validation_run_id": "run-ok-1",
        "direction_completion": {
            "expected_revision": 1,
            "evidence": [{"id": "e.1", "kind": "test", "summary": "Passed.", "source": "pytest"}],
            "hypotheses": [],
            "risks": [],
            "criteria": [{"id": "d.1", "status": "met", "evidence_ids": ["e.1"]}],
        },
    }
    fenced = "Output:\n```json\n" + json.dumps(payload, ensure_ascii=False) + "\n```"
    parsed = parse_analysis_report_json(fenced)
    assert parsed["title"] == "Layered Audit"

    result = finalize_analysis_report_json(fenced, agent=agent)
    assert result["status"] == "success"
    assert result["task_direction_status"] == "completed"

    # Strict schema violation inside code fence must still fail with StructuredOutputParseError
    bad_fenced = '```json\n{"title": "Only title"}\n```'
    with pytest.raises(StructuredOutputParseError) as bad_exc:
        parse_analysis_report_json(bad_fenced)
    assert bad_exc.value.repair_attempted is True
    assert isinstance(bad_exc.value.repair_error, AnalysisReportContractError)

    # Unrepairable JSON string passed as decisive_evidence raises AnalysisReportContractError
    with pytest.raises(AnalysisReportContractError, match="decisive_evidence"):
        finalize_analysis_report(
            title="X",
            conclusion="Y",
            decisive_evidence="not json at all",
            priorities=[],
            appendix_sections=[],
            validation_run_id="run-ok-1",
            direction_completion={},
            agent=agent,
        )
