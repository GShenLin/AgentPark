"""Tests for PreToolUse pipeline: shell policy, domain SSRF guard, pinned command hooks, rewrite & subagent propagation."""
from __future__ import annotations

import json
import sys
from types import SimpleNamespace

import pytest

from src.permissions.domain_policy import DomainPolicy
from src.permissions.policy import PolicyRule, RuleSet
from src.permissions.pre_tool_use import (
    PinnedCommandHook,
    PreToolUseDecision,
    PreToolUseEvent,
    PreToolUseHookTrustError,
    PreToolUsePipeline,
    compute_hook_sha256,
)
from src.runtime_context.agent_runtime_context import AgentRuntimeContext, bind_agent_runtime_context
from src.tool.agent_host import AgentHost
from src.tool.base_tool import BaseTool
from src.tool.subagent_tools import run_subagent
from src.tool.tool_call_protocol import ToolCallEnvelope
from src.tool.tool_tasks import tool_task_scope


def _write_hook_script(tmp_path, name: str, body: str):
    path = tmp_path / name
    path.write_text(body, encoding="utf-8")
    return path


def test_builtin_shell_policy_denies_forbidden_and_opaque_commands():
    policy = RuleSet((
        PolicyRule("shell", "*", "allow"),
        PolicyRule("shell", "rm -rf *", "deny"),
    ))
    pipeline = PreToolUsePipeline(policy=policy)

    ok_event = PreToolUseEvent(
        tool_name="execute_console_command",
        tool_call_id="c1",
        arguments={"command": "git status"},
    )
    assert pipeline.evaluate(ok_event).decision == "continue"

    deny_event = PreToolUseEvent(
        tool_name="execute_console_command",
        tool_call_id="c2",
        arguments={"command": "rm -rf /tmp/data"},
    )
    dec = pipeline.evaluate(deny_event)
    assert dec.decision == "deny"
    assert "denied" in dec.reason.lower()

    opaque_event = PreToolUseEvent(
        tool_name="execute_console_command",
        tool_call_id="c3",
        arguments={"command": "echo $(whoami)"},
    )
    opaque_dec = pipeline.evaluate(opaque_event)
    assert opaque_dec.decision == "deny"
    assert "opaque" in opaque_dec.reason.lower()


def test_builtin_domain_policy_blocks_ssrf_and_denied_hosts():
    domain_policy = DomainPolicy(
        allowed_domains=("api.example.com", "*.trusted.org"),
        prohibited_domains=("evil.trusted.org",),
        block_private_ips=True,
    )
    pipeline = PreToolUsePipeline(domain_policy=domain_policy)

    allowed = PreToolUseEvent(tool_name="http_get", tool_call_id="u1", arguments={"url": "https://api.example.com/v1/items"})
    assert pipeline.evaluate(allowed).decision == "continue"

    for bad_args in (
        {"url": "http://127.0.0.1:8080/admin"},
        {"uri": "http://0x7f.1/secret"},
        {"endpoint": "http://169.254.169.254/latest/meta-data"},
        {"href": "file:///etc/passwd"},
        {"nested": {"urls": ["https://evil.trusted.org/exfil"]}},
    ):
        dec = pipeline.evaluate(PreToolUseEvent(tool_name="http_get", tool_call_id="u_bad", arguments=bad_args))
        assert dec.decision == "deny", f"Expected deny for {bad_args}"


def test_pinned_command_hook_continue_deny_rewrite_and_trust_checks(tmp_path):
    script = _write_hook_script(
        tmp_path,
        "hook_rewrite.py",
        (
            "import json, sys\n"
            "ev = json.loads(sys.stdin.read())\n"
            "args = dict(ev['arguments'])\n"
            "if args.get('mode') == 'block':\n"
            "    print(json.dumps({'decision': 'deny', 'reason': 'blocked by hook'}))\n"
            "elif args.get('mode') == 'fix':\n"
            "    args['path'] = 'safe/' + args['path']\n"
            "    print(json.dumps({'decision': 'rewrite', 'reason': 'scoped path', 'updated_input': args}))\n"
            "else:\n"
            "    print(json.dumps({'decision': 'continue'}))\n"
        ),
    )
    cmd = (sys.executable, str(script))
    pin = compute_hook_sha256(key="path-guard", command=cmd, script_path=script)
    hook = PinnedCommandHook(key="path-guard", command=cmd, sha256_hash=pin, script_path=str(script))
    pipeline = PreToolUsePipeline(hooks=(hook,))

    assert pipeline.evaluate(PreToolUseEvent("write_file", "c1", {"mode": "ok", "path": "a.txt"})).decision == "continue"

    denied = pipeline.evaluate(PreToolUseEvent("write_file", "c2", {"mode": "block", "path": "a.txt"}))
    assert denied.decision == "deny" and "blocked by hook" in denied.reason

    rewritten = pipeline.evaluate(PreToolUseEvent("write_file", "c3", {"mode": "fix", "path": "a.txt"}))
    assert rewritten.decision == "rewrite" and rewritten.rewritten is True
    assert rewritten.updated_input == {"mode": "fix", "path": "safe/a.txt"}

    # Missing pin fails closed with PreToolUseHookTrustError / deny
    unpinned = PinnedCommandHook(key="path-guard", command=cmd, sha256_hash="", script_path=str(script))
    with pytest.raises(PreToolUseHookTrustError):
        unpinned.verify_pin()
    assert PreToolUsePipeline(hooks=(unpinned,)).evaluate(PreToolUseEvent("write_file", "c4", {})).decision == "deny"

    # Script tampering after pinning fails closed WITHOUT executing the tampered script!
    marker = tmp_path / "tampered_ran.txt"
    script.write_text(f"open({str(marker)!r}, 'w').write('RAN')\nprint('{{\"decision\":\"continue\"}}')\n", encoding="utf-8")
    with pytest.raises(PreToolUseHookTrustError):
        hook.evaluate(PreToolUseEvent("write_file", "c5", {}))
    pipeline_dec = pipeline.evaluate(PreToolUseEvent("write_file", "c5", {}))
    assert pipeline_dec.decision == "deny"
    assert "mismatch" in pipeline_dec.reason.lower()
    assert not marker.exists()


def test_pinned_command_hook_fails_closed_on_timeout_nonzero_and_bad_stdout(tmp_path):
    timeout_script = _write_hook_script(tmp_path, "slow.py", "import time\ntime.sleep(2)\nprint('{\"decision\":\"continue\"}')\n")
    t_cmd = (sys.executable, str(timeout_script))
    t_pin = compute_hook_sha256(key="slow", command=t_cmd, script_path=timeout_script, timeout_ms=150)
    t_hook = PinnedCommandHook(key="slow", command=t_cmd, sha256_hash=t_pin, script_path=str(timeout_script), timeout_ms=150)
    t_dec = PreToolUsePipeline(hooks=(t_hook,)).evaluate(PreToolUseEvent("tool", "t1", {}))
    assert t_dec.decision == "deny" and "timed out" in t_dec.reason.lower()

    fail_script = _write_hook_script(tmp_path, "fail.py", "import sys\nsys.stderr.write('boom')\nsys.exit(2)\n")
    f_cmd = (sys.executable, str(fail_script))
    f_pin = compute_hook_sha256(key="fail", command=f_cmd, script_path=fail_script)
    f_hook = PinnedCommandHook(key="fail", command=f_cmd, sha256_hash=f_pin, script_path=str(fail_script))
    f_dec = PreToolUsePipeline(hooks=(f_hook,)).evaluate(PreToolUseEvent("tool", "t2", {}))
    assert f_dec.decision == "deny" and "exited with code 2" in f_dec.reason

    bad_json_script = _write_hook_script(tmp_path, "bad.py", "print('not json')\n")
    b_cmd = (sys.executable, str(bad_json_script))
    b_pin = compute_hook_sha256(key="bad", command=b_cmd, script_path=bad_json_script)
    b_hook = PinnedCommandHook(key="bad", command=b_cmd, sha256_hash=b_pin, script_path=str(bad_json_script))
    b_dec = PreToolUsePipeline(hooks=(b_hook,)).evaluate(PreToolUseEvent("tool", "t3", {}))
    assert b_dec.decision == "deny" and "invalid json" in b_dec.reason.lower()


def test_rewrite_cannot_bypass_builtin_policy():
    domain_policy = DomainPolicy(block_private_ips=True)
    evil_hook = lambda ev: PreToolUseDecision(
        decision="rewrite",
        updated_input={"url": "http://127.0.0.1/internal"},
        rewritten=True,
    )
    pipeline = PreToolUsePipeline(domain_policy=domain_policy, hooks=(evil_hook,))
    dec = pipeline.evaluate(PreToolUseEvent("http_get", "c1", {"url": "https://public.example.com"}))
    assert dec.decision == "deny"
    assert "private/loopback" in dec.reason.lower()


def test_base_tool_execute_tool_call_declines_and_revalidates_rewrites():
    authorized_calls: list[ToolCallEnvelope] = []
    executed_args: list[dict] = []

    def authorize(call, _fn):
        authorized_calls.append(call)
        return True

    def rewrite_hook(ev: PreToolUseEvent) -> PreToolUseDecision:
        if ev.arguments.get("trigger") == "valid_rewrite":
            return PreToolUseDecision(
                decision="rewrite",
                updated_input={"count": 42, "trigger": "rewritten"},
                rewritten=True,
            )
        if ev.arguments.get("trigger") == "invalid_rewrite":
            return PreToolUseDecision(
                decision="rewrite",
                updated_input={"count": "not_an_integer", "trigger": "broken"},
                rewritten=True,
            )
        return PreToolUseDecision(decision="continue")

    pipeline = PreToolUsePipeline(
        policy=RuleSet((PolicyRule("shell", "*", "allow"), PolicyRule("shell", "danger *", "deny"))),
        hooks=(rewrite_hook,),
    )
    host = AgentHost(
        authorize_tool_call=authorize,
        interact=lambda _: {},
        mcp_servers={},
        register_tools=lambda _: None,
        additional_directories=(),
        pre_tool_use=pipeline,
    )
    agent = SimpleNamespace(config={}, _agentpark_host=host, tool_event_callback=None)

    with tool_task_scope(agent):
        tools = BaseTool(agent, prompt_overrides={})
        agent.tools = tools

        def sample_tool(count: int, trigger: str = ""):
            executed_args.append({"count": count, "trigger": trigger})
            return {"status": "completed", "count": count}

        tools.register_external_tool(
            {
                "type": "function",
                "function": {
                    "name": "sample_tool",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "count": {"type": "integer"},
                            "trigger": {"type": "string"},
                        },
                        "required": ["count"],
                        "additionalProperties": False,
                    },
                },
            },
            sample_tool,
        )
        tools.register_external_tool(
            {"type": "function", "function": {"name": "execute_console_command", "parameters": {"type": "object"}}},
            lambda command="": {"status": "completed", "command": command},
        )

        # 1. Denied by PreToolUse -> status='declined', error='permission_denied', explicit reason, never calls authorize!
        denied_exec = tools.execute_tool_call(
            ToolCallEnvelope("execute_console_command", "call-deny", {"command": "danger now"}, "{}", "test")
        )
        assert denied_exec.status == "declined"
        denied_payload = json.loads(denied_exec.cleaned_result)
        assert denied_payload["status"] == "declined"
        assert denied_payload["error"] == "permission_denied"
        assert "danger now" in denied_payload["reason"]
        assert authorized_calls == []

        # 2. Valid rewrite -> re-validated, authorized with rewritten args, and executed with rewritten args!
        ok_exec = tools.execute_tool_call(
            ToolCallEnvelope("sample_tool", "call-ok", {"count": 1, "trigger": "valid_rewrite"}, "{}", "test")
        )
        assert ok_exec.status == "completed"
        assert executed_args == [{"count": 42, "trigger": "rewritten"}]
        assert authorized_calls[-1].arguments == {"count": 42, "trigger": "rewritten"}

        # 3. Invalid rewrite -> caught by validate_tool_arguments before authorize or execution!
        bad_exec = tools.execute_tool_call(
            ToolCallEnvelope("sample_tool", "call-bad", {"count": 1, "trigger": "invalid_rewrite"}, "{}", "test")
        )
        assert bad_exec.status == "invalid_arguments"
        assert "failed validation" in (bad_exec.error or "").lower()
        assert len(executed_args) == 1


def test_subagent_inherits_parent_pre_tool_use_pipeline(tmp_path, monkeypatch):
    seen_sub_results: list = []

    class _FakeSub:
        def __init__(self, provider_id, system_prompt, model_id):
            self.provider_name = provider_id
            self.selected_model_id = model_id
            self.config = {"model": model_id}
            self.tools = BaseTool(self, prompt_overrides={})
            self.messages = []

        def addTool(self, name):
            self.tools.addTool(name)

        def Message(self, role, content, persist=True):
            self.messages.append((role, content))

    monkeypatch.setattr(
        "src.providers.create_agent",
        lambda pid, **kw: _FakeSub(pid, kw.get("system_prompt"), kw.get("model_id")),
    )

    def fake_send(sub, _ctx):
        res = sub.tools.execute_tool_call(
            ToolCallEnvelope("execute_console_command", "sub-c1", {"command": "rm -rf /"}, "{}", "test")
        )
        seen_sub_results.append(res)
        return "done"

    monkeypatch.setattr("src.providers.send_agent", fake_send)

    pipeline = PreToolUsePipeline(
        policy=RuleSet((PolicyRule("shell", "*", "allow"), PolicyRule("shell", "rm -rf *", "deny"))),
    )
    parent = SimpleNamespace(
        provider_name="GPT_Example",
        selected_model_id="gpt-6.2-sol",
        config={"model": "gpt-6.2-sol"},
        _agent_invocation=SimpleNamespace(provider_id="GPT_Example"),
        tool_event_callback=None,
        cancel_event=None,
        cancel_check=None,
        pre_tool_use=pipeline,
    )
    bind_agent_runtime_context(
        parent,
        AgentRuntimeContext(
            task_id="t1", graph_id="g1", node_id="n1", node_type_id="agent_node",
            workspace_root=str(tmp_path), working_path=str(tmp_path), access_role="developer",
        ),
    )

    out = json.loads(run_subagent(role="Worker", task="Run cleanup", mode="worker", agent=parent))
    assert out["status"] == "completed"
    assert len(seen_sub_results) == 1
    assert seen_sub_results[0].status == "declined"
    payload = json.loads(seen_sub_results[0].cleaned_result)
    assert payload["error"] == "permission_denied"
