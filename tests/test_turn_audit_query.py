from __future__ import annotations

import json
from pathlib import Path

import pytest

from src.web_backend.turn_audit_query import get_turn_audit, list_turn_audits


TRACE_ID = "trace_20260727"
CALL_ID = "call_apply_patch"


def _write_jsonl(path: Path, records: list[dict[str, object]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "".join(json.dumps(record, ensure_ascii=False) + "\n" for record in records),
        encoding="utf-8",
    )


def _build_complete_turn(tmp_path: Path, session_id: str = "default") -> tuple[Path, Path]:
    memories_root = tmp_path / "memories"
    node_dir = memories_root / "default" / "Agent1"
    if session_id != "default":
        node_dir = node_dir / "sessions" / session_id
    artifact_path = node_dir / "tool_artifacts" / "patches" / "change.json"
    artifact_path.parent.mkdir(parents=True)
    artifact_path.write_text(
        json.dumps(
            {
                "schema": "agentpark.apply_patch.v1",
                "operations": [
                    {"type": "update", "path": "src/example.py"},
                    {"type": "add", "path": "tests/test_example.py"},
                ],
            }
        ),
        encoding="utf-8",
    )

    _write_jsonl(
        node_dir / "runtime_events.jsonl",
        [
            {
                "ts": "2026-07-27T08:00:00+08:00",
                "event": "runtime_notice",
                "trace_id": TRACE_ID,
                "runtime_event": {
                    "type": "runtime_notice",
                    "stage": "node_run_start",
                    "provider": "openai",
                },
            },
            {
                "ts": "2026-07-27T08:00:01+08:00",
                "event": "tool_call_start",
                "trace_id": TRACE_ID,
                "runtime_event": {
                    "call_id": CALL_ID,
                    "name": "apply_patch",
                    "arguments": {"patch": "*** Begin Patch"},
                },
            },
            {
                "ts": "2026-07-27T08:00:02+08:00",
                "event": "tool_call_end",
                "trace_id": TRACE_ID,
                "runtime_event": {
                    "call_id": CALL_ID,
                    "name": "apply_patch",
                    "status": "completed",
                    "duration_ms": 1000,
                    "result_preview": "Done",
                },
            },
            {
                "ts": "2026-07-27T08:00:03+08:00",
                "event": "runtime_notice",
                "trace_id": TRACE_ID,
                "runtime_event": {
                    "type": "runtime_notice",
                    "stage": "node_run_summary",
                    "provider": "openai",
                    "message": json.dumps(
                        {"status": "completed", "duration_ms": 3000}
                    ),
                },
            },
        ],
    )
    _write_jsonl(
        node_dir / "archive" / "2026-07-27" / "messages.jsonl",
        [
            {
                "id": "user-message",
                "trace_id": TRACE_ID,
                "role": "user",
                "created_at": "2026-07-27T08:00:00+08:00",
                "parts": [{"type": "text", "text": "请修改示例代码"}],
            },
            {
                "id": "assistant-message",
                "trace_id": TRACE_ID,
                "role": "assistant",
                "created_at": "2026-07-27T08:00:03+08:00",
                "parts": [{"type": "text", "text": "修改完成"}],
            },
            {
                "id": "other-trace-message",
                "trace_id": "another_trace",
                "role": "assistant",
                "created_at": "2026-07-27T08:00:04+08:00",
                "parts": [{"type": "text", "text": "不应出现在本轮审查中"}],
            },
        ],
    )
    tool_calls_path = tmp_path / "tool_calls.jsonl"
    _write_jsonl(
        tool_calls_path,
        [
            {
                "call_id": CALL_ID,
                "tool_name": "apply_patch",
                "tool_call_arguments": {"patch": "*** Begin Patch"},
                "result": json.dumps({"artifact_path": str(artifact_path)}),
                "result_preview": "Done",
            }
        ],
    )
    return memories_root, tool_calls_path


@pytest.mark.parametrize("session_id", ["default", "a" * 32])
def test_turn_audit_joins_messages_tools_and_file_changes(tmp_path: Path, session_id: str) -> None:
    memories_root, tool_calls_path = _build_complete_turn(tmp_path, session_id)
    conversation_dir = memories_root / "default" / "Agent1"
    if session_id != "default":
        conversation_dir = conversation_dir / "sessions" / session_id

    catalog = list_turn_audits(
        start_date_text="2026-07-26",
        end_date_text="2026-07-28",
        memories_root=str(memories_root),
    )

    assert catalog["start_date"] == "2026-07-26"
    assert catalog["end_date"] == "2026-07-28"
    assert catalog["available_graph_ids"] == ["default"]
    assert catalog["available_node_ids"] == ["Agent1"]
    assert len(catalog["turns"]) == 1
    assert catalog["turns"][0]["session_id"] == session_id
    assert catalog["turns"][0]["question"] == "请修改示例代码"
    assert catalog["turns"][0]["answer_preview"] == "修改完成"
    assert catalog["turns"][0]["audit_completeness"] == "complete"

    detail = get_turn_audit(
        trace_id=TRACE_ID,
        graph_id="default",
        node_id="Agent1",
        session_id=session_id,
        memories_root=str(memories_root),
        tool_calls_path=str(tool_calls_path),
    )

    assert detail["tool_calls"][0]["name"] == "apply_patch"
    assert detail["tool_calls"][0]["artifacts"][0]["data"]["schema"] == (
        "agentpark.apply_patch.v1"
    )
    assert detail["file_changes"] == [
        {
            "path": "src/example.py",
            "operation": "update",
            "call_id": CALL_ID,
            "artifact_path": str(
                conversation_dir
                / "tool_artifacts"
                / "patches"
                / "change.json"
            ),
        },
        {
            "path": "tests/test_example.py",
            "operation": "add",
            "call_id": CALL_ID,
            "artifact_path": str(
                conversation_dir
                / "tool_artifacts"
                / "patches"
                / "change.json"
            ),
        },
    ]
    assert {item["kind"] for item in detail["timeline"]} >= {
        "run_start",
        "user",
        "tool_call",
        "assistant",
        "run_end",
    }
    assert all(
        "不应出现在本轮审查中" not in str(item)
        for item in detail["timeline"]
    )


def test_turn_audit_keeps_matching_traces_in_separate_sessions(tmp_path: Path) -> None:
    memories_root, tool_calls_path = _build_complete_turn(tmp_path)
    node_dir = memories_root / "default" / "Agent1"
    session_id = "b" * 32
    session_dir = node_dir / "sessions" / session_id
    records = [json.loads(line) for line in (node_dir / "runtime_events.jsonl").read_text(encoding="utf-8").splitlines()]
    artifact = session_dir / "runtime_event_artifacts" / "summary.json"
    artifact.parent.mkdir(parents=True)
    artifact.write_text(json.dumps({"status": "completed", "duration_ms": 5000}), encoding="utf-8")
    records[-1]["runtime_event"]["message_artifact"] = {
        "type": "runtime_event_artifact",
        "artifact_path": "runtime_event_artifacts/summary.json",
    }
    _write_jsonl(session_dir / "runtime_events.jsonl", records)
    _write_jsonl(session_dir / "messages.jsonl", [{
        "id": "session-question", "trace_id": TRACE_ID, "role": "user",
        "created_at": "2026-07-27T08:00:00+08:00",
        "parts": [{"type": "text", "text": "独立会话问题"}],
    }])

    catalog = list_turn_audits(
        start_date_text="2026-07-27", end_date_text="2026-07-27",
        graph_id="default", node_id="Agent1", memories_root=str(memories_root),
    )
    assert {(turn["session_id"], turn["question"]) for turn in catalog["turns"]} == {
        ("default", "请修改示例代码"), (session_id, "独立会话问题"),
    }
    detail = get_turn_audit(
        trace_id=TRACE_ID, graph_id="default", node_id="Agent1", session_id=session_id,
        memories_root=str(memories_root), tool_calls_path=str(tool_calls_path),
    )
    assert detail["turn"]["duration_ms"] == 5000
    assert [item["id"] for item in detail["messages"]] == ["session-question"]
    # The root session's tool artifact must not leak into a different session.
    assert detail["tool_calls"][0]["artifacts"] == []


@pytest.mark.parametrize("session_id", ["../Agent2", "sessions", "A" * 32, ""])
def test_turn_audit_rejects_invalid_session(tmp_path: Path, session_id: str) -> None:
    with pytest.raises(ValueError, match="session"):
        get_turn_audit(
            trace_id=TRACE_ID, graph_id="default", node_id="Agent1", session_id=session_id,
            memories_root=str(tmp_path),
        )


def test_turn_audit_endpoint_routes_session_query(tmp_path: Path, monkeypatch) -> None:
    from types import SimpleNamespace
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from src.web_backend import turn_audit_query
    from src.web_backend.settings_api import SettingsApiDomain

    session_id = "c" * 32
    memories_root, _ = _build_complete_turn(tmp_path, session_id)
    monkeypatch.setattr(turn_audit_query, "_get_graphs_dir", lambda: str(memories_root))
    app = FastAPI()
    app.get("/api/turn-audits/{trace_id}")(SettingsApiDomain(SimpleNamespace()).get_turn_audit)
    with TestClient(app) as client:
        params = {"graph_id": "default", "node_id": "Agent1", "session_id": session_id}
        response = client.get(f"/api/turn-audits/{TRACE_ID}", params=params)
        assert response.status_code == 200
        assert response.json()["turn"]["session_id"] == session_id
        assert response.json()["turn"]["question"] == "请修改示例代码"
        assert response.json()["token_usage"] == {
            "input_tokens": {"total": None, "reported_rounds": 0},
            "output_tokens": {"total": None, "reported_rounds": 0},
        }
        params["session_id"] = "../Agent2"
        assert client.get(f"/api/turn-audits/{TRACE_ID}", params=params).status_code == 400


def test_turn_audit_sums_reported_tokens_per_trace_and_direction(tmp_path: Path) -> None:
    memories_root = tmp_path / "memories"

    def model_notice(trace_id: str, request_index: int, usage: dict[str, object] | None = None):
        payload: dict[str, object] = {"request_index": request_index}
        stage = "provider_request_summary"
        if usage is not None:
            payload["usage"] = usage
            stage = "provider_request_completed"
        return {
            "ts": "2026-07-27T09:00:00+08:00",
            "trace_id": trace_id,
            "event": "runtime_notice",
            "runtime_event": {"type": "runtime_notice", "stage": stage, "message": payload},
        }

    second_completion = model_notice(TRACE_ID, 2, {"input_tokens": 16})
    other_trace = "other_trace"
    _write_jsonl(memories_root / "default" / "Agent1" / "runtime_events.jsonl", [
        model_notice(TRACE_ID, 1),
        model_notice(TRACE_ID, 1, {"input_tokens": 40, "output_tokens": 5}),
        model_notice(TRACE_ID, 2),
        second_completion,
        second_completion,
        model_notice(TRACE_ID, 3, {"input_tokens": -1, "output_tokens": True}),
        model_notice(TRACE_ID, 4),
        model_notice(other_trace, 1, {"input_tokens": 0}),
    ])

    def detail(trace_id: str):
        return get_turn_audit(
            trace_id=trace_id, graph_id="default", node_id="Agent1",
            memories_root=str(memories_root), tool_calls_path=str(tmp_path / "tool_calls.jsonl"),
        )

    selected = detail(TRACE_ID)
    assert len(selected["model_rounds"]) == 4
    assert selected["token_usage"] == {
        "input_tokens": {"total": 56, "reported_rounds": 2},
        "output_tokens": {"total": 5, "reported_rounds": 1},
    }
    assert detail(other_trace)["token_usage"] == {
        "input_tokens": {"total": 0, "reported_rounds": 1},
        "output_tokens": {"total": None, "reported_rounds": 0},
    }


def test_turn_audit_marks_finished_but_incomplete_chain_partial(tmp_path: Path) -> None:
    memories_root = tmp_path / "memories"
    node_dir = memories_root / "default" / "Agent1"
    _write_jsonl(
        node_dir / "runtime_events.jsonl",
        [
            {
                "ts": "2026-07-27T09:00:00+08:00",
                "event": "tool_call_start",
                "trace_id": TRACE_ID,
                "runtime_event": {"call_id": CALL_ID, "name": "shell_command"},
            },
            {
                "ts": "2026-07-27T09:00:01+08:00",
                "event": "runtime_notice",
                "trace_id": TRACE_ID,
                "runtime_event": {
                    "type": "runtime_notice",
                    "stage": "node_run_summary",
                    "message": {"status": "completed", "duration_ms": 1000},
                },
            },
        ],
    )
    _write_jsonl(
        node_dir / "archive" / "2026-07-27" / "messages.jsonl",
        [
            {
                "id": "user-message",
                "trace_id": TRACE_ID,
                "role": "user",
                "created_at": "2026-07-27T09:00:00+08:00",
                "parts": [{"type": "text", "text": "执行命令"}],
            }
        ],
    )

    catalog = list_turn_audits(
        start_date_text="2026-07-27",
        end_date_text="2026-07-27",
        memories_root=str(memories_root),
    )

    assert catalog["turns"][0]["audit_completeness"] == "partial"


@pytest.mark.parametrize("value", ["", "2026/07/27", "not-a-date"])
def test_turn_audit_rejects_invalid_date(value: str, tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        list_turn_audits(
            start_date_text=value,
            end_date_text="2026-07-27",
            memories_root=str(tmp_path),
        )


def test_turn_audit_rejects_reversed_date_range(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="start_date"):
        list_turn_audits(
            start_date_text="2026-07-28",
            end_date_text="2026-07-27",
            memories_root=str(tmp_path),
        )
