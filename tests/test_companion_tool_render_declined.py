from __future__ import annotations

from src.cli_commands.companion_tool_render import render_tool_event_lines


def test_render_user_declined_tool_event_distinct_from_failure():
    payload = {
        "type": "tool_call_end",
        "name": "execute_console_command",
        "status": "declined",
        "reason": "User rejected shell command",
        "duration_ms": 15,
    }

    lines = render_tool_event_lines(payload)

    assert lines[0] == "tool execute_console_command: [declined] (15 ms)"
    assert lines[1] == "  reason: User rejected shell command"
    assert not any("error:" in line for line in lines)
    assert not any("exit" in line for line in lines)


def test_render_policy_declined_tool_event_even_if_exit_code_present():
    payload = {
        "type": "tool_call_end",
        "name": "execute_console_command",
        "status": "permission_denied",
        "exit_code": 1,
        "decline_reason": "Command blocked by policy rule",
    }

    lines = render_tool_event_lines(payload)

    assert lines[0] == "tool execute_console_command: [declined: policy]"
    assert lines[1] == "  reason: Command blocked by policy rule"
    assert not any("failed (exit" in line for line in lines)


def test_render_nonzero_exit_code_distinct_from_declined():
    payload = {
        "type": "tool_call_end",
        "name": "execute_console_command",
        "status": "failed",
        "exit_code": 2,
        "duration_ms": 88,
        "error": "pytest exited with status 2",
    }

    lines = render_tool_event_lines(payload)

    assert lines[0] == "tool execute_console_command: failed (exit 2) (88 ms)"
    assert lines[1] == "  error: pytest exited with status 2"
    assert not any("[declined" in line for line in lines)


def test_render_completed_tool_event_preserves_existing_format():
    payload = {
        "type": "tool_call_end",
        "name": "execute_console_command",
        "status": "completed",
        "duration_ms": 42,
    }

    lines = render_tool_event_lines(payload)

    assert lines == ["tool execute_console_command: completed (42 ms)"]
