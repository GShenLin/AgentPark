"""Claude node runtime and protocol adapters."""

from .contracts import ClaudeSessionSpec


def __getattr__(name: str):
    if name == "ClaudeSessionManager":
        from .session_manager import ClaudeSessionManager

        return ClaudeSessionManager
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = ["ClaudeSessionManager", "ClaudeSessionSpec"]
