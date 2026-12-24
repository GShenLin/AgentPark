"""ACP tool lifecycle and output rules shared by live and resumed calls."""
from __future__ import annotations

TERMINAL_TOOL_STATUSES = {"completed", "failed", "cancelled"}


def validate_terminal_ids(ids: object) -> list[str]:
    if not isinstance(ids, list) or any(not isinstance(tid, str) or not tid.strip() for tid in ids):
        raise ValueError("ACP terminal references require non-empty string terminal IDs.")
    return list(dict.fromkeys(ids))


def merge_tool_update(tool: dict, update: dict) -> None:
    """Track ACP terminal references separately from the tool call ID and display content."""
    tool.update({k: v for k, v in update.items() if v is not None and k != "terminal_ids"})
    content = update.get("content")
    if isinstance(content, list):
        ids = validate_terminal_ids([
            part.get("terminalId") for part in content
            if isinstance(part, dict) and part.get("type") == "terminal"
        ])
        # A final output block may replace the display content while reporting
        # the exit status for the previously bound terminal.
        if ids:
            tool["terminal_ids"] = ids
        elif tool.get("status") not in TERMINAL_TOOL_STATUSES:
            tool.pop("terminal_ids", None)


def is_background_tool(tool: dict, arguments: object = None) -> bool:
    if tool.get("background") is True:
        return True
    if tool.get("status") == "in_progress" and tool.get("terminal_ids"):
        return True
    raw_input = tool.get("rawInput")
    args = raw_input if isinstance(raw_input, dict) else arguments
    return isinstance(args, dict) and args.get("IsDaemon") is True


def pending_tool(tool: dict, arguments: object) -> dict:
    """Use the same persisted representation for prompt boundaries and broker checkpoints."""
    entry = {"name": tool["name"], "arguments": arguments}
    if is_background_tool(tool, arguments):
        entry["background"] = True
    if tool.get("terminal_ids"):
        entry["terminal_ids"] = list(tool["terminal_ids"])
    return entry


def tool_can_suspend(tool: dict, arguments: object = None) -> bool:
    status = tool.get("status")
    return status == "pending" or (status in (None, "in_progress") and is_background_tool(tool, arguments))


def tool_awaits_user_reply(tool: dict, arguments: object = None) -> bool:
    return tool.get("status") == "pending" and not is_background_tool(tool, arguments)


def extract_tool_output(tool: dict) -> object:
    output = tool["rawOutput"] if "rawOutput" in tool else tool.get("content", [])
    if "rawOutput" in tool and tool.get("content"):
        output = {"output": tool["rawOutput"], "content": tool["content"]}
    meta = tool.get("_meta")
    terminal_exit = meta.get("terminal_exit") if isinstance(meta, dict) else None
    if isinstance(terminal_exit, dict) and terminal_exit.get("terminal_id") in tool.get("terminal_ids", ()):
        return {"terminal_exit": terminal_exit, "output": output}
    return output
