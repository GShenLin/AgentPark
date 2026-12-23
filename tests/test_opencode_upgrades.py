"""Tests for OpenCode-inspired upgrades: Shadow Git snapshot/revert with TTL GC,
apply_patch missHint, algebraic zero-ReDoS permission policy, and 5-level overflow degradation.
"""
from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path

import pytest

from functions.apply_patch_tool import apply_patch
from src.conversation_context.overflow_degradation import (
    DegradationLevel,
    estimate_text_tokens,
    flatten_and_drop_oldest,
    shrink_for_retry,
)
from src.permissions.policy import (
    PolicyRule,
    RuleSet,
    UnverifiableShellCommandError,
    default_safe_policy,
    evaluate_shell_command,
    fallback,
    linear_wildcard_match,
    override,
)
from src.workspace_git.shadow_snapshot import ShadowGitSnapshotStore, ShadowSnapshotError


def _init_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "-C", str(repo), "init"], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Tester"], check=True)
    (repo / "keep.txt").write_text("v1\n", encoding="utf-8")
    (repo / "remove_me.txt").write_text("original\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def test_shadow_git_snapshot_capture_fast_path_restore_and_ttl_gc(tmp_path):
    repo = tmp_path / "repo"
    storage = tmp_path / "shadow_storage"
    _init_repo(repo)
    head_before = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()

    store = ShadowGitSnapshotStore(repo, storage, max_snapshots=2, ttl_seconds=120)
    snap1 = store.capture(mutated=True, label="before-edit")
    assert snap1.cached is False and len(snap1.tree_id) == 40
    assert (store.git_dir / "objects" / "info" / "alternates").is_file()

    # Clean/read-only capture spawns 0 git processes and returns cached tree in <1ms!
    t0 = time.perf_counter()
    cached = store.capture(mutated=False)
    assert cached.cached is True and cached.tree_id == snap1.tree_id
    assert (time.perf_counter() - t0) * 1000 < 5.0

    # Mutate tracked file, delete tracked file, and create a new untracked file.
    (repo / "keep.txt").write_text("v2-broken\n", encoding="utf-8")
    (repo / "remove_me.txt").unlink()
    (repo / "brand_new.txt").write_text("temp artifact\n", encoding="utf-8")
    snap2 = store.capture(mutated=True, changed_paths=["keep.txt", "remove_me.txt", "brand_new.txt"])
    assert snap2.tree_id != snap1.tree_id

    # Surgical restore brings worktree back to snap1 and removes brand_new.txt without touching real .git!
    restored = store.restore(snap1.tree_id)
    assert (repo / "keep.txt").read_text(encoding="utf-8") == "v1\n"
    assert (repo / "remove_me.txt").read_text(encoding="utf-8") == "original\n"
    assert not (repo / "brand_new.txt").exists()
    assert "brand_new.txt" in restored["deleted"]

    head_after = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
    assert head_after == head_before

    # TTL / max_snapshots GC prunes excess snapshots cleanly (fixing OpenCode's unbounded leak).
    store.capture(mutated=True, label="third")
    gc_res = store.prune_expired(run_gc=False)
    assert gc_res["kept"] == 2 and gc_res["pruned"] == 1

    # Overly broad directory guard rejects a worktree containing storage_root.
    with pytest.raises(ShadowSnapshotError, match="overly broad"):
        ShadowGitSnapshotStore(tmp_path, storage)


def test_apply_patch_miss_hint_already_applied_and_closest_lines(tmp_path):
    target = tmp_path / "demo.py"
    target.write_text(
        "def alpha():\n    return 1\n\ndef beta():\n    value = 42\n    return value\n",
        encoding="utf-8",
    )

    # 1. Already-applied detection
    already_patch = (
        "*** Begin Patch\n"
        f"*** Update File: {target}\n"
        "@@\n"
        "-    value = 10\n"
        "+    value = 42\n"
        "*** End Patch"
    )
    r1 = json.loads(apply_patch(already_patch))
    assert r1["status"] == "error"
    assert "already applied near line 5" in r1["error"]

    # 2. Closest numbered lines hint when context drifted
    miss_patch = (
        "*** Begin Patch\n"
        f"*** Update File: {target}\n"
        "@@\n"
        " def beta():\n"
        "-    value = 999\n"
        "+    value = 100\n"
        "*** End Patch"
    )
    r2 = json.loads(apply_patch(miss_patch))
    assert r2["status"] == "error"
    assert "Closest lines in file" in r2["error"]
    assert "L4: def beta():" in r2["error"]
    assert "L5:     value = 42" in r2["error"]


def test_algebraic_permission_policy_and_zero_redos_glob():
    # Saved 'allow' via fallback settles 'ask' but NEVER overrides 'deny'!
    base = override(
        default_safe_policy(),
        RuleSet((
            PolicyRule("shell", "git status *", "allow"),
            PolicyRule("shell", "rm -rf *", "deny"),
            PolicyRule("shell", "npm publish*", "ask"),
        )),
    )
    saved = RuleSet((
        PolicyRule("shell", "rm -rf *", "allow"),  # MUST NOT override base deny!
        PolicyRule("shell", "npm publish*", "allow"),  # Settles base ask -> allow!
    ))
    effective = fallback(base, saved)

    assert effective.evaluate("shell", "git status").effect == "allow"
    assert effective.evaluate("shell", "rm -rf /tmp/x").effect == "deny"
    assert effective.evaluate("shell", "npm publish --tag beta").effect == "allow"
    assert effective.evaluate("external_directory", "/etc/passwd").effect == "ask"
    assert effective.evaluate("read", ".env.local").effect == "ask"
    assert effective.evaluate("read", ".env.example").effect == "allow"
    assert effective.evaluate("artifact_publish", "pkg").effect == "ask"  # EXPLICIT_ACTIONS immune to '*'
    assert effective.evaluate_all("shell", ["git status", "rm -rf /"]).effect == "deny"

    # Fail-closed opaque shell guard when any shell deny rule exists
    with pytest.raises(UnverifiableShellCommandError, match="command-substitution"):
        evaluate_shell_command(effective, "echo $(whoami)")
    with pytest.raises(UnverifiableShellCommandError, match="dynamic-execution"):
        evaluate_shell_command(effective, "eval 'rm -rf /'")

    # Without shell deny rules, opaque shell falls back to 'ask' (or 'deny' when unattended)
    no_deny = default_safe_policy()
    assert evaluate_shell_command(no_deny, "echo $(date)").effect == "ask"
    assert evaluate_shell_command(no_deny, "echo $(date)", unattended=True).effect == "deny"

    # Linear-time glob handles pathological ReDoS input instantly (<1ms)
    t0 = time.perf_counter()
    assert linear_wildcard_match("*a*a*a*a*a*a*a*a*a*b", "a" * 60 + "c") is False
    assert (time.perf_counter() - t0) * 1000 < 2.0


def test_five_level_deterministic_overflow_degradation_and_shrink_steps():
    messages = [{"role": "system", "content": "You are a coding assistant."}]
    for i in range(6):
        messages.extend([
            {"role": "user", "content": f"Turn {i}: investigate failure in service_{i}."},
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [{"id": f"c{i}", "type": "function", "function": {"name": "run", "arguments": json.dumps({"cmd": f"pytest test_{i}.py", "pad": "x" * 600})}}],
            },
            {"role": "tool", "tool_call_id": f"c{i}", "content": (f"Log line {i}: " + "A" * 120 + "\n") * 40},
            {"role": "assistant", "content": f"Fixed issue {i} and verified tests."},
        ])

    # Tight budget forces progressive oldest-first degradation while protecting newest exchange!
    res = flatten_and_drop_oldest(messages, target_tokens=1500, clip_chars=400)
    assert res.estimated_tokens <= 1500
    assert res.original_tokens > 6000
    assert res.exchange_levels[-1] < DegradationLevel.OMITTED
    assert any("service_5" in str(m.get("content", "")) for m in res.messages)
    # Earlier exchanges degrade at least as much as newer ones.
    assert res.exchange_levels[0] >= res.exchange_levels[-1]

    # shrink_for_retry tightens target deterministically across attempts.
    s0 = shrink_for_retry(messages, budget_tokens=4000, attempt=0)
    s3 = shrink_for_retry(messages, budget_tokens=4000, attempt=3)
    assert s3.target_tokens < s0.target_tokens and s3.estimated_tokens <= s0.estimated_tokens

    # CJK-aware token estimation does not severely underestimate Chinese text.
    assert estimate_text_tokens("中文上下文压缩性能对比测试") > len("中文上下文压缩性能对比测试") // 4
