"""Regression tests for session cache, skill load cache, and memory archive optimizations."""
from __future__ import annotations

import json
from pathlib import Path
from uuid import uuid4

from nodes.agent_skill_loader import load_node_skills
from src.capabilities.discovery_cache import invalidate_discovery_cache
from src.node_storage.memory.writer import append_node_memory_entry, append_node_memory_entry_once
from src.node_storage.node_session_store import (
    create_session,
    list_sessions,
    move_session,
    read_session,
    write_session,
)


def _write_skill(root: Path, name: str, *, description: str = "desc", body: str = "Body") -> Path:
    skill_dir = root / name
    skill_dir.mkdir(parents=True, exist_ok=True)
    skill_md = skill_dir / "SKILL.md"
    skill_md.write_text(
        f"---\nname: {name}\ndescription: {description}\n---\n\n{body}\n",
        encoding="utf-8",
    )
    return skill_dir


def test_session_cache_write_through_external_edits_and_isolation(tmp_path):
    cfg = str(tmp_path / "config.json")
    Path(cfg).write_text("{}", encoding="utf-8")

    s1 = create_session(cfg, "First")
    s2 = create_session(cfg, "Second")
    rows = list_sessions(cfg)
    assert [r["id"] for r in rows] == ["default", s2["id"], s1["id"]]

    # Mutating returned dicts must not pollute cache
    rows[0]["title"] = "MUTATED"
    rows[1]["title"] = "MUTATED2"
    assert list_sessions(cfg)[0]["title"] != "MUTATED"
    read_s2 = read_session(cfg, s2["id"])
    assert read_s2["title"] == "Second"
    read_s2["title"] = "MUTATED_READ"
    assert read_session(cfg, s2["id"])["title"] == "Second"

    # Write-through move_session and delete
    move_session(cfg, s1["id"], s2["id"], after=False)
    assert [r["id"] for r in list_sessions(cfg)] == ["default", s1["id"], s2["id"]]
    write_session(cfg, {**s1, "deleted": True})
    assert [r["id"] for r in list_sessions(cfg)] == ["default", s2["id"]]

    # External edit to default.json, order.json, and externally created session dir
    ext_id = uuid4().hex
    ext_dir = tmp_path / "sessions" / ext_id
    ext_dir.mkdir(parents=True)
    (ext_dir / "session.json").write_text(
        json.dumps({"id": ext_id, "title": "External", "created_at": "2026-12-07T00:00:00+00:00", "archived": False}),
        encoding="utf-8",
    )
    default_doc = {
        "id": "default", "title": "ExtDefault", "created_at": "", "archived": False, "title_source": "manual",
    }
    (tmp_path / "sessions" / "default.json").write_text(json.dumps(default_doc), encoding="utf-8")
    (tmp_path / "sessions" / "order.json").write_text(json.dumps([ext_id, "default", s2["id"]]), encoding="utf-8")

    refreshed = list_sessions(cfg)
    assert [r["id"] for r in refreshed] == [ext_id, "default", s2["id"]]
    assert refreshed[1]["title"] == "ExtDefault"


def test_skill_cache_reloads_on_edits_and_isolates_mutations(tmp_path):
    invalidate_discovery_cache("skills")
    skill_dir = _write_skill(tmp_path, "demo", description="v1", body="Hello v1")

    first = load_node_skills(["demo"], skill_root=str(tmp_path))[0]
    second = load_node_skills(["demo"], skill_root=str(tmp_path))[0]
    assert first.description == "v1"
    assert second == first

    # Mutating mcp_server_configs on returned SkillDefinition must not leak into cache
    first.mcp_server_configs["injected"] = {"command": "bad"}
    third = load_node_skills(["demo"], skill_root=str(tmp_path))[0]
    assert third.mcp_server_configs == {}

    # Modify SKILL.md -> cache refreshes immediately
    (skill_dir / "SKILL.md").write_text("---\nname: demo\ndescription: v2\n---\n\nHello v2\n", encoding="utf-8")
    updated = load_node_skills(["demo"], skill_root=str(tmp_path))[0]
    assert updated.description == "v2"
    assert "Hello v2" in updated.content

    # Add skill.json -> dir stamp changes -> script_tools loaded
    (skill_dir / "scripts").mkdir()
    (skill_dir / "scripts" / "echo.py").write_text("print('hi')\n", encoding="utf-8")
    (skill_dir / "skill.json").write_text(
        json.dumps(
            {
                "scripts": [
                    {
                        "id": "echo",
                        "name": "Echo",
                        "description": "echo",
                        "entry": "scripts/echo.py",
                        "argsSchema": {"type": "object", "properties": {}, "additionalProperties": False},
                        "cwd": ".",
                        "timeoutSeconds": 5,
                        "allowWrite": False,
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    with_script = load_node_skills(["demo"], skill_root=str(tmp_path))[0]
    assert len(with_script.script_tools) == 1

    # Add agents/*.yaml dependency -> dir stamp changes -> tool dependency loaded
    agents_dir = skill_dir / "agents"
    agents_dir.mkdir()
    (agents_dir / "deps.yaml").write_text("dependencies:\n  tools:\n    - type: tool\n      value: read_file\n", encoding="utf-8")
    with_dep = load_node_skills(["demo"], skill_root=str(tmp_path))[0]
    assert with_dep.tools == ("read_file",)

    # Explicit invalidation hook clears cache
    invalidate_discovery_cache("skills")
    after_inv = load_node_skills(["demo"], skill_root=str(tmp_path))[0]
    assert after_inv.tools == ("read_file",)


def test_memory_hysteresis_and_dedup_after_archive(tmp_path, monkeypatch):
    mem = str(tmp_path / "memory.md")
    msg = str(tmp_path / "messages.jsonl")
    monkeypatch.setattr("src.node_storage.memory.writer._read_max_active_memory_entries", lambda: 40)

    # 20 user-assistant pairs = 40 entries (<= 40, no archive yet)
    for i in range(20):
        assert append_node_memory_entry_once(mem, msg, "user", {"id": f"u_{i}", "role": "user", "text": f"q{i}"})
        assert append_node_memory_entry_once(mem, msg, "assistant", {"id": f"a_{i}", "role": "assistant", "text": f"r{i}"})
    assert not (tmp_path / "archive").exists()

    # Dedup skips existing IDs
    assert not append_node_memory_entry_once(mem, msg, "user", {"id": "u_0", "role": "user", "text": "dup"})

    # 41st entry exceeds 40 -> batch hysteresis archives ~20 at turn boundary, leaving <= 40 active
    append_node_memory_entry(mem, msg, "user", {"id": "u_20", "role": "user", "text": "trigger"})
    active_lines = Path(msg).read_text(encoding="utf-8").splitlines()
    archived_files = list((tmp_path / "archive").rglob("messages.jsonl"))
    assert archived_files
    archived_lines = [line for p in archived_files for line in p.read_text(encoding="utf-8").splitlines()]
    assert len(active_lines) <= 21
    assert len(active_lines) + len(archived_lines) == 41

    # Dedup still works on surviving active entries after archive rotation
    assert not append_node_memory_entry_once(mem, msg, "user", {"id": "u_19", "role": "user", "text": "dup active"})
    assert append_node_memory_entry_once(mem, msg, "assistant", {"id": "a_20", "role": "assistant", "text": "ok"})
    assert not append_node_memory_entry_once(mem, msg, "assistant", {"id": "a_20", "role": "assistant", "text": "dup"})
