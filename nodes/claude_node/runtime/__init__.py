"""Claude node runtime and protocol adapters."""

from src.harness.claude_sdk import ensure_sdk_on_path

from .contracts import ClaudeSessionSpec

ensure_sdk_on_path()


def __getattr__(name: str):
    if name == "ClaudeSessionManager":
        ensure_sdk_on_path()
        from .session_manager import ClaudeSessionManager

        return ClaudeSessionManager
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = ["ClaudeSessionManager", "ClaudeSessionSpec"]
